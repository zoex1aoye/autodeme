"""测试：确定性骨架生成与 AST 结构同构验收闸门。"""

from __future__ import annotations

from pathlib import Path

from autodeme.compiler.scaffold import (
    check_python_ast_conformance,
    generate_python_skeleton_from_reference,
    render_jinja_template,
)


def test_deterministic_scaffold_and_ast_conformance_gate(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "modules/refund").mkdir(parents=True)
    (proj / "modules/refund/service.py").write_text(
        "def submit_refund(amount: int, applicant: str) -> dict:\n"
        '    """提交退款审批。"""\n'
        '    return {"amount": amount, "applicant": applicant}\n',
        encoding="utf-8",
    )

    sc = generate_python_skeleton_from_reference(
        proj,
        "modules/refund/service.py",
        "modules/coupon/service.py",
        name_replacements={"refund": "coupon", "退款": "优惠券"},
    )
    assert sc.created_files == ["modules/coupon/service.py"]
    assert sc.slots == ["SLOT:submit_coupon"]

    gate_before = check_python_ast_conformance(
        proj,
        "modules/refund/service.py",
        "modules/coupon/service.py",
        name_replacements={"refund": "coupon"},
    )
    assert gate_before.passed is False
    assert "未实现" in gate_before.summary

    (proj / "modules/coupon/service.py").write_text(
        "def submit_coupon(amount: int) -> dict:\n"
        '    """提交优惠券审批。"""\n'
        '    return {"amount": amount}\n',
        encoding="utf-8",
    )
    gate_drift = check_python_ast_conformance(
        proj,
        "modules/refund/service.py",
        "modules/coupon/service.py",
        name_replacements={"refund": "coupon"},
    )
    assert gate_drift.passed is False
    assert "参数漂移" in gate_drift.summary

    (proj / "modules/coupon/service.py").write_text(
        "def submit_coupon(amount: int, applicant: str) -> dict:\n"
        '    """提交优惠券审批。"""\n'
        '    return {"amount": amount, "applicant": applicant}\n',
        encoding="utf-8",
    )
    gate_ok = check_python_ast_conformance(
        proj,
        "modules/refund/service.py",
        "modules/coupon/service.py",
        name_replacements={"refund": "coupon"},
    )
    assert gate_ok.passed is True


def test_render_jinja_template() -> None:
    out = render_jinja_template("Hello {{ name }}!", {"name": "autodeme"})
    assert out == "Hello autodeme!"
