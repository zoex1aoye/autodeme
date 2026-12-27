"""确定性骨架生成器（照猫画虎）与 AST 结构同构验收闸门。"""

from __future__ import annotations

import ast
from pathlib import Path

from jinja2 import Environment, StrictUndefined
from pydantic import BaseModel, Field

from autodeme.assets.resolver import ensure_within_root
from autodeme.models import GateCheckResult


class ScaffoldResult(BaseModel):
    """骨架生成产物说明。"""

    created_files: list[str] = Field(default_factory=list)
    slots: list[str] = Field(default_factory=list)


def render_jinja_template(template_text: str, context: dict[str, object]) -> str:
    """使用 StrictUndefined 渲染模板，缺失变量直接失败不静默输出空串。"""
    env = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
    return env.from_string(template_text).render(**context)


def _format_function_signature(fn: ast.FunctionDef | ast.AsyncFunctionDef, new_name: str) -> str:
    """从参考函数 AST 重建精确签名（保留参数名、类型注解与返回注解）。"""
    prefix = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
    args_src = ast.unparse(fn.args)
    ret_src = f" -> {ast.unparse(fn.returns)}" if fn.returns is not None else ""
    return f"{prefix} {new_name}({args_src}){ret_src}:"


def generate_python_skeleton_from_reference(
    project_root: str | Path,
    reference_file: str | Path,
    target_file: str | Path,
    *,
    name_replacements: dict[str, str] | None = None,
    slot_hint: str = "请按 Plan IR 实现业务逻辑",
) -> ScaffoldResult:
    """照着参考 Python 模块 A 确定性抽取函数/类签名骨架，在目标文件 B 中生成受控槽位。"""
    root = Path(project_root).resolve(strict=True)
    ref_path = ensure_within_root(root, reference_file)
    tgt_path = ensure_within_root(root, target_file)

    replacements = name_replacements or {}
    tree = ast.parse(ref_path.read_text(encoding="utf-8"))

    lines: list[str] = []
    slots: list[str] = []

    def rename(ident: str) -> str:
        out = ident
        for old, new in replacements.items():
            out = out.replace(old, new)
        return out

    # 保留导入语句，保证依赖结构同构
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            lines.append(ast.unparse(node))

    if lines:
        lines.append("")

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_name = rename(node.name)
            slot_id = f"SLOT:{fn_name}"
            slots.append(slot_id)
            doc = ast.get_docstring(node) or f"{fn_name}。"
            doc = rename(doc)
            lines.append(_format_function_signature(node, fn_name))
            lines.append(f'    """{doc}"""')
            lines.append(f"    # TODO: [{slot_id}] {slot_hint}")
            lines.append("    raise NotImplementedError")
            lines.append("")

    tgt_path.parent.mkdir(parents=True, exist_ok=True)
    tgt_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    return ScaffoldResult(
        created_files=[tgt_path.relative_to(root).as_posix()],
        slots=slots,
    )


def check_python_ast_conformance(
    project_root: str | Path,
    reference_file: str | Path,
    target_file: str | Path,
    *,
    name_replacements: dict[str, str] | None = None,
    require_docstrings: bool = True,
) -> GateCheckResult:
    """确定性 AST 同构验收闸门：检查目标文件 B 是否与参考文件 A 签名一致且无未填槽位。"""
    root = Path(project_root).resolve(strict=True)
    ref_path = ensure_within_root(root, reference_file)
    tgt_path = ensure_within_root(root, target_file)

    if not tgt_path.exists():
        return GateCheckResult(
            name="python_ast_conformance",
            passed=False,
            summary=f"目标文件不存在: {target_file}",
        )

    replacements = name_replacements or {}

    def rename(ident: str) -> str:
        out = ident
        for old, new in replacements.items():
            out = out.replace(old, new)
        return out

    ref_src = ref_path.read_text(encoding="utf-8")
    tgt_src = tgt_path.read_text(encoding="utf-8")

    try:
        ref_tree = ast.parse(ref_src)
        tgt_tree = ast.parse(tgt_src)
    except SyntaxError as exc:
        return GateCheckResult(
            name="python_ast_conformance",
            passed=False,
            summary=f"语法错误: {exc}",
        )

    errors: list[str] = []

    if "NotImplementedError" in tgt_src or "# TODO: [SLOT:" in tgt_src:
        errors.append("存在未实现的槽位占位符（NotImplementedError / TODO: [SLOT:]）")

    ref_funcs = {
        rename(n.name): n
        for n in ref_tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    tgt_funcs = {
        n.name: n for n in tgt_tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    for expected_name, ref_fn in ref_funcs.items():
        if expected_name not in tgt_funcs:
            errors.append(f"缺少预期函数: {expected_name}")
            continue
        tgt_fn = tgt_funcs[expected_name]
        ref_args = [a.arg for a in ref_fn.args.args]
        tgt_args = [a.arg for a in tgt_fn.args.args]
        if ref_args != tgt_args:
            errors.append(f"函数 {expected_name} 参数漂移: 期望 {ref_args}, 实际 {tgt_args}")
        if require_docstrings and not ast.get_docstring(tgt_fn):
            errors.append(f"函数 {expected_name} 缺少 docstring")

    if errors:
        return GateCheckResult(
            name="python_ast_conformance",
            passed=False,
            summary="; ".join(errors),
        )

    return GateCheckResult(
        name="python_ast_conformance",
        passed=True,
        summary=f"AST 结构同构检查通过（核验 {len(ref_funcs)} 个函数签名）",
    )
