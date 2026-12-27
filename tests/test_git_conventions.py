"""测试：Git 分支命名与 Commit 规范渲染及元数据 JSON 安全解析。"""

from __future__ import annotations

from datetime import UTC, datetime

from autodeme.assets.git_conventions import (
    parse_metadata_response,
    render_branch_name,
    render_commit_message,
    sanitize_slug,
)


def test_sanitize_slug_cleans_invalid_chars_and_fallbacks() -> None:
    assert sanitize_slug("Coupon Approval__v2!") == "coupon-approval-v2"
    assert sanitize_slug("  ---foo///bar---  ") == "foo-bar"
    assert sanitize_slug("纯中文需求无英文") == "task"
    assert sanitize_slug("") == "task"
    assert len(sanitize_slug("a" * 50, max_len=20)) == 20
    assert not sanitize_slug("abc-" * 10, max_len=10).endswith("-")


def test_render_branch_name_default_and_custom_templates() -> None:
    fixed_now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    assert (
        render_branch_name(
            change_type="feat",
            slug="example-task",
            now=fixed_now,
        )
        == "feat/12/example-task"
    )
    assert (
        render_branch_name(
            "{type}/{month}/{slug}",
            change_type="feat",
            slug="Coupon Approval!",
            now=fixed_now,
        )
        == "feat/12/coupon-approval"
    )
    assert (
        render_branch_name(
            "{type}/{yyyymm}-{slug}",
            change_type="feat",
            slug="example-task",
            now=fixed_now,
        )
        == "feat/202612-example-task"
    )
    assert (
        render_branch_name(
            "{type}/{date}-{ticket}-{slug}",
            change_type="FIX",
            slug="race condition",
            ticket="",
            now=fixed_now,
        )
        == "fix/20261224-race-condition"
    )
    # 清理非法字符、多余斜杠和 .lock
    bad_ref = render_branch_name(
        "{type}//{slug}.lock",
        change_type="feat",
        slug="weird:name?here",
        now=fixed_now,
    )
    assert "//" not in bad_ref
    assert not bad_ref.endswith(".lock")
    assert ":" not in bad_ref and "?" not in bad_ref


def test_render_commit_message_handles_empty_and_nonempty_scope() -> None:
    assert (
        render_commit_message(
            "{type}({scope}): {subject}",
            change_type="feat",
            scope="coupon",
            subject="新增优惠券审批模块",
        )
        == "feat(coupon): 新增优惠券审批模块"
    )
    # scope 为空时自动去掉 ()
    assert (
        render_commit_message(
            "{type}({scope}): {subject}",
            change_type="feat",
            scope="",
            subject="新增优惠券审批模块",
        )
        == "feat: 新增优惠券审批模块"
    )
    assert (
        render_commit_message(
            "[{ticket}] {type}({scope}): {subject}",
            change_type="fix",
            scope="auth",
            subject="修复超时",
            ticket="",
        )
        == "fix(auth): 修复超时"
    )


def test_parse_metadata_response_json_fence_and_safe_fallback() -> None:
    allowed = ["feat", "fix", "refactor", "docs"]

    # 标准 markdown code fence JSON
    fenced = (
        "```json\n"
        '{"title": "优惠券审批改造", "type": "feat", '
        '"scope": "coupon", "slug": "coupon-approval"}\n'
        "```"
    )
    assert parse_metadata_response(
        fenced,
        allowed_types=allowed,
        fallback_text="默认标题",
    ) == ("优惠券审批改造", "feat", "coupon", "coupon-approval")

    # 非法 type 降级为 feat
    bad_type = (
        '{"title": "修改文档", "type": "unknown_type", "scope": "docs", "slug": "Update Docs"}'
    )
    title, change_type, scope, slug = parse_metadata_response(
        bad_type,
        allowed_types=allowed,
        fallback_text="更新文档",
    )
    assert title == "修改文档"
    assert change_type == "feat"
    assert scope == "docs"
    assert slug == "update-docs"

    # 非 JSON 垃圾输出安全降级
    title_fb, type_fb, scope_fb, slug_fb = parse_metadata_response(
        "抱歉，我无法输出 JSON。",
        allowed_types=["fix", "docs"],
        fallback_text="### 修复订单超卖问题。补充测试",
    )
    assert title_fb == "修复订单超卖问题"
    assert type_fb == "fix"
    assert scope_fb == ""
    assert slug_fb == "task"
