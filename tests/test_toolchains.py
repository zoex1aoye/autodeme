"""全局多版本工具链（Git / 多 Java / 多 Node / Maven）发现、持久化与合并测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from autodeme.compiler.compiler import NodeCompiler
from autodeme.ledger.store import LedgerStore
from autodeme.models import GlobalToolchains, Receipt, ToolchainEntry
from autodeme.sdk_adapter.adapter import FakeRunner
from autodeme.semantic import env_detect
from autodeme.workflow.machine import OrchestratorService


async def _make_service(tmp_path: Path) -> OrchestratorService:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    return OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(
            handler=lambda req: Receipt(node_id=req.node_id, status="ok", summary="ok")
        ),
    )


@pytest.mark.asyncio
async def test_ledger_global_toolchains_persistence(tmp_path: Path) -> None:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    empty = await ledger.get_global_toolchains()
    assert empty.entries == []
    assert empty.default_for("java") is None

    payload = GlobalToolchains(
        entries=[
            ToolchainEntry(
                id="java-21",
                kind="java",
                name="JDK 21",
                path="/opt/jdk-21/bin/java",
                version="21.0.2",
                source="manual",
                is_default=True,
            ),
            ToolchainEntry(
                id="node-22",
                kind="node",
                name="Node 22",
                path="/opt/node-22/bin/node",
                version="v22.1.0",
                source="auto",
                is_default=True,
            ),
        ]
    )
    await ledger.save_global_toolchains(payload)

    reloaded = await ledger.get_global_toolchains()
    assert len(reloaded.entries) == 2
    assert reloaded.default_for("java") is not None
    assert reloaded.default_for("java").id == "java-21"
    assert reloaded.default_for("node") is not None
    assert reloaded.default_for("node").id == "node-22"
    assert reloaded.default_for("git") is None


@pytest.mark.asyncio
async def test_upsert_toggles_default_within_same_kind(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)

    java17 = ToolchainEntry(
        id="java-17",
        kind="java",
        name="JDK 17",
        path="/jdks/17/bin/java",
        source="manual",
        is_default=True,
    )
    java21 = ToolchainEntry(
        id="java-21",
        kind="java",
        name="JDK 21",
        path="/jdks/21/bin/java",
        source="manual",
        is_default=True,
    )
    node20 = ToolchainEntry(
        id="node-20",
        kind="node",
        name="Node 20",
        path="/nodes/20/bin/node",
        source="manual",
        is_default=True,
    )
    node22 = ToolchainEntry(
        id="node-22",
        kind="node",
        name="Node 22",
        path="/nodes/22/bin/node",
        source="manual",
        is_default=False,
    )

    await service.upsert_toolchain_entry(java17)
    await service.upsert_toolchain_entry(node20)
    await service.upsert_toolchain_entry(java21)
    tc = await service.upsert_toolchain_entry(node22)

    assert tc.default_for("java") is not None
    assert tc.default_for("java").id == "java-21"
    assert tc.default_for("node") is not None
    assert tc.default_for("node").id == "node-20"
    by_id = {e.id: e for e in tc.entries}
    assert by_id["java-17"].is_default is False
    assert by_id["java-21"].is_default is True
    assert by_id["node-20"].is_default is True
    assert by_id["node-22"].is_default is False

    # 切换 Node 默认为 node-22 不影响 Java 默认
    tc = await service.upsert_toolchain_entry(node22.model_copy(update={"is_default": True}))
    assert tc.default_for("node").id == "node-22"
    assert tc.default_for("java").id == "java-21"


@pytest.mark.asyncio
async def test_delete_toolchain_entry(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)
    e1 = ToolchainEntry(
        id="git-1",
        kind="git",
        name="System Git",
        path="/usr/bin/git",
        is_default=True,
    )
    e2 = ToolchainEntry(
        id="mvn-1",
        kind="maven",
        name="Maven 3.9",
        path="/opt/maven/bin/mvn",
        is_default=True,
    )
    await service.upsert_toolchain_entry(e1)
    await service.upsert_toolchain_entry(e2)

    tc = await service.delete_toolchain_entry("git-1")
    assert [e.id for e in tc.entries] == ["mvn-1"]


@pytest.mark.asyncio
async def test_scan_and_merge_preserves_manual_and_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await _make_service(tmp_path)
    manual_java = ToolchainEntry(
        id="manual-java-17",
        kind="java",
        name="My JDK 17",
        path=str(tmp_path / "jdk17" / "bin" / "java"),
        version="17.0.9",
        source="manual",
        is_default=True,
    )
    await service.upsert_toolchain_entry(manual_java)

    discovered = [
        ToolchainEntry(
            id="auto-java-dup",
            kind="java",
            name="Auto JDK 17",
            path=str(tmp_path / "jdk17" / "bin" / "java"),
            version="17.0.9",
            source="auto",
            is_default=True,
        ),
        ToolchainEntry(
            id="auto-java-21",
            kind="java",
            name="Auto JDK 21",
            path=str(tmp_path / "jdk21" / "bin" / "java"),
            version="21.0.2",
            source="auto",
            is_default=False,
        ),
        ToolchainEntry(
            id="auto-node-22",
            kind="node",
            name="Auto Node 22",
            path=str(tmp_path / "node22" / "bin" / "node"),
            version="v22.0.0",
            source="auto",
            is_default=True,
        ),
    ]
    monkeypatch.setattr(
        "autodeme.workflow.machine.discover_toolchains",
        lambda *, run_version=True: discovered,
    )

    merged = await service.scan_and_merge_toolchains(run_version=False)
    by_id = {e.id: e for e in merged.entries}

    assert "manual-java-17" in by_id
    assert "auto-java-dup" not in by_id
    assert "auto-java-21" in by_id
    assert "auto-node-22" in by_id
    assert by_id["manual-java-17"].source == "manual"
    assert by_id["manual-java-17"].is_default is True
    assert by_id["auto-java-21"].is_default is False
    assert by_id["auto-node-22"].is_default is True
    assert merged.default_for("java").id == "manual-java-17"
    assert merged.default_for("node").id == "auto-node-22"


def test_discover_toolchains_mocked_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    git_bin = tmp_path / "bin" / "git"
    java17_home = fake_home / ".jdks" / "temurin-17"
    java21_home = fake_home / ".cache" / "autodeme" / "jdk-21"
    node20_bin = fake_home / ".nvm" / "versions" / "node" / "v20.11.0" / "bin" / "node"
    node22_bin = fake_home / ".volta" / "tools" / "image" / "node" / "22.2.0" / "bin" / "node"
    mvn_bin = tmp_path / "maven" / "bin" / "mvn"

    for f in (
        git_bin,
        java17_home / "bin" / "java",
        java21_home / "bin" / "java",
        node20_bin,
        node22_bin,
        mvn_bin,
    ):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("JAVA_HOME", str(java17_home))
    monkeypatch.setenv("MAVEN_HOME", str(tmp_path / "maven"))
    monkeypatch.delenv("M2_HOME", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    which_map = {
        "git": str(git_bin),
        "java": str(java17_home / "bin" / "java"),  # 与 JAVA_HOME 重复，应去重
        "node": str(node20_bin),  # 与 nvm 重复，应去重
        "mvn": str(mvn_bin),  # 与 MAVEN_HOME 重复，应去重
    }
    monkeypatch.setattr(env_detect.shutil, "which", lambda cmd: which_map.get(cmd))

    entries = env_detect.discover_toolchains(run_version=False)
    by_kind: dict[str, list[ToolchainEntry]] = {}
    for entry in entries:
        by_kind.setdefault(entry.kind, []).append(entry)

    assert len(by_kind["git"]) == 1
    assert by_kind["git"][0].is_default is True

    assert len(by_kind["maven"]) == 1
    assert by_kind["maven"][0].is_default is True

    java_paths = [e.path for e in by_kind["java"]]
    assert str((java17_home / "bin" / "java").resolve(strict=False)) in java_paths
    assert str((java21_home / "bin" / "java").resolve(strict=False)) in java_paths
    assert sum(1 for e in by_kind["java"] if e.is_default) == 1
    assert by_kind["java"][0].is_default is True

    node_paths = [e.path for e in by_kind["node"]]
    assert str(node20_bin.resolve(strict=False)) in node_paths
    assert str(node22_bin.resolve(strict=False)) in node_paths
    assert sum(1 for e in by_kind["node"] if e.is_default) == 1
    assert by_kind["node"][0].is_default is True


def test_dotfile_hints_build_env_and_block_setx_path(tmp_path: Path) -> None:
    from autodeme.sdk_adapter.adapter import check_bash_db_command
    from autodeme.semantic.env_detect import build_toolchain_env, detect_project_toolchain_hints

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".java-version").write_text("17.0.10\n", encoding="utf-8")
    (proj / ".nvmrc").write_text("v20.11.0\n", encoding="utf-8")
    hints = detect_project_toolchain_hints(proj)
    assert hints["java"] == "17.0.10"
    assert hints["node"] == "20.11.0"

    jdk17 = tmp_path / "jdk17"
    (jdk17 / "bin").mkdir(parents=True)
    jdk21 = tmp_path / "jdk21"
    (jdk21 / "bin").mkdir(parents=True)
    entries = [
        ToolchainEntry(
            id="j21",
            kind="java",
            name="JDK 21",
            path=str(jdk21),
            version="21.0.5",
            is_default=True,
        ),
        ToolchainEntry(
            id="j17",
            kind="java",
            name="JDK 17",
            path=str(jdk17),
            version="17.0.10",
            is_default=False,
        ),
    ]
    child_env = build_toolchain_env(entries, base_env={"PATH": "/usr/bin"}, project_root=proj)
    assert child_env["JAVA_HOME"] == str(jdk17)
    assert child_env["PATH"].startswith(str(jdk17 / "bin"))

    ok, reason = check_bash_db_command('setx /M PATH "C:\\foo"')
    assert ok is False
    assert "setx PATH" in reason
