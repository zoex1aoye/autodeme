"""Plan IR 结构化范围回填、目录前缀写边界与 {CHANGED_MODULES} 定向验收闸门测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from autodeme.compiler.compiler import NodeCompiler
from autodeme.db.vault import SecretVault
from autodeme.ledger.store import LedgerStore
from autodeme.models import PlanIR
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
from autodeme.workflow.machine import (
    OrchestratorService,
    extract_plan_ir_block,
    resolve_changed_targets,
)


def test_extract_plan_ir_block_valid_and_fallback() -> None:
    base = PlanIR(requirement="按职务控制数据权限", focus_paths=["backend/services/mod-a/"])
    md = """# 设计方案
核心改造在 mod-a 与 mod-b。

```json:plan_ir
{
  "summary": "fail-closed 加固两域 ScopeService",
  "target_files": ["backend/services/mod-a/", "backend/services/mod-b/"],
  "forbidden_paths": ["backend/system/", "frontend/"],
  "acceptance_commands": ["mvn -o -f backend/pom.xml -pl {CHANGED_MODULES} -am test"]
}
```
"""
    extracted = extract_plan_ir_block(md, base)
    assert extracted is not None
    assert extracted.requirement == "按职务控制数据权限"
    assert extracted.focus_paths == ["backend/services/mod-a/"]
    assert extracted.summary == "fail-closed 加固两域 ScopeService"
    assert extracted.target_files == [
        "backend/services/mod-a/",
        "backend/services/mod-b/",
    ]
    assert extracted.forbidden_paths == ["backend/system/", "frontend/"]
    assert extracted.acceptance_commands == [
        "mvn -o -f backend/pom.xml -pl {CHANGED_MODULES} -am test"
    ]

    # 非法 JSON 与无关 JSON 安全返回 None
    assert extract_plan_ir_block("```json:plan_ir\n{bad json\n```", base) is None
    assert extract_plan_ir_block('```json\n{"foo": 1}\n```', base) is None
    assert extract_plan_ir_block("纯文本无代码块", base) is None


async def test_resolve_changed_targets_maven_modules(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)

    be = tmp_path / "backend"
    mod_a = be / "services" / "mod-a"
    mod_b = be / "services" / "mod-b"
    mod_a.mkdir(parents=True)
    mod_b.mkdir(parents=True)
    (be / "pom.xml").write_text("<project/>", encoding="utf-8")
    (mod_a / "pom.xml").write_text("<project/>", encoding="utf-8")
    (mod_b / "pom.xml").write_text("<project/>", encoding="utf-8")
    f_a = mod_a / "A.java"
    f_b = mod_b / "B.java"
    f_a.write_text("class A {}\n", encoding="utf-8")
    f_b.write_text("class B {}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    # 修改 mod_a，新增 mod_b 测试文件
    f_a.write_text("class A { int x = 1; }\n", encoding="utf-8")
    f_new = mod_b / "BTest.java"
    f_new.write_text("class BTest {}\n", encoding="utf-8")

    files, mods = await resolve_changed_targets(tmp_path, maven_root_rel="backend")
    assert "backend/services/mod-a/A.java" in files
    assert "backend/services/mod-b/BTest.java" in files
    assert mods == ["services/mod-a", "services/mod-b"]


async def test_stage2_auto_populates_plan_ir_and_enforces_dir_scope(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod_a").mkdir()
    (repo / "mod_b").mkdir()
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    def _handler(req, guard):
        if req.node_id == "plan":
            md = (
                "方案设计完毕。\n"
                "```json:plan_ir\n"
                '{"summary": "仅改 mod_a", "target_files": ["mod_a/"], '
                '"forbidden_paths": ["mod_b/"]}\n'
                "```"
            )
            return NodeRunOutput(ok=True, summary="方案设计完毕", final_text=md, session_id="s-2")
        if req.node_id == "implement":
            # Stage 3 必须收到 Stage 2 自动回填并冻结的目录级写边界 mod_a/
            assert req.allowed_write_paths == ["mod_a/"]
            assert guard.check_write("mod_a/new_file.py")[0] is True
            assert guard.check_write("mod_b/other.py")[0] is False
            return NodeRunOutput(ok=True, summary="ok", final_text="ok", session_id="s-3")
        return NodeRunOutput(ok=True, summary="ok", final_text="ok", session_id="s-1")

    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(_handler),
        secret_vault=SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False),
    )
    proj = await service.register_project(repo, name="范围回填项目", template="default_4")
    await service.update_project_config(proj.model_copy(update={"acceptance_commands": ["true"]}))
    sess = await service.create_session(proj.project_id, title="范围回填测试")

    await service.run_stage_turn(sess.task_id, "需求对齐")
    await service.freeze_and_advance(sess.task_id)  # -> plan
    sess = await service.run_stage_turn(sess.task_id, "产出方案与范围")
    assert sess.plan.target_files == ["mod_a/"]
    assert sess.plan.forbidden_paths == ["mod_b/"]
    assert sess.artifacts["plan"].plan_ir is not None
    assert sess.artifacts["plan"].plan_ir.target_files == ["mod_a/"]

    done = await service.freeze_and_advance(sess.task_id)  # -> implement -> verify -> DONE
    assert done.status.value == "done"
