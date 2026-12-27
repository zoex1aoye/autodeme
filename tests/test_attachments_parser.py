"""需求阶段多格式附件确定性预解析器测试（HTML / DOCX / XLSX / PDF / TXT / legacy .doc）。"""

from __future__ import annotations

from pathlib import Path

from autodeme.attachments import parse_attachment, parse_attachments_batch


def test_parse_html_strips_noise_and_keeps_semantics(tmp_path: Path) -> None:
    html_file = tmp_path / "prd.html"
    html_file.write_text(
        """
        <html>
          <head><title>投标终止需求</title><style>.x{color:red}</style></head>
          <body>
            <!-- secret comment -->
            <script>alert('xss')</script>
            <svg><path d="M0 0"/></svg>
            <h1>核心目标</h1>
            <p>支持撤回后终止流程。</p>
            <table>
              <tr><th>字段</th><th>说明</th></tr>
              <tr><td>status</td><td>保持 WITHDRAWN</td></tr>
            </table>
            <a href="javascript:void(0)">坏链接</a>
            <a href="https://example.com/spec">参考规范</a>
          </body>
        </html>
        """,
        encoding="utf-8",
    )
    res = parse_attachment(html_file, tmp_path / "out")
    assert res.ok is True
    assert res.markdown_path is not None
    md = Path(res.markdown_path).read_text(encoding="utf-8")
    assert "核心目标" in md
    assert "支持撤回后终止流程" in md
    assert "WITHDRAWN" in md
    assert "alert('xss')" not in md
    assert "color:red" not in md
    assert "secret comment" not in md
    assert "javascript:" not in md
    assert "https://example.com/spec" in md


def test_parse_docx_and_xlsx_to_markdown(tmp_path: Path) -> None:
    import openpyxl
    from docx import Document

    docx_path = tmp_path / "spec.docx"
    doc = Document()
    doc.add_heading("功能需求", level=1)
    doc.add_paragraph("新增终止流程按钮。")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "阶段"
    tbl.cell(0, 1).text = "说明"
    tbl.cell(1, 0).text = "req"
    tbl.cell(1, 1).text = "需求对齐"
    doc.save(str(docx_path))

    xlsx_path = tmp_path / "fields.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "字段口径"
    ws.append(["字段名", "类型", "备注"])
    ws.append(["winbidAtYuan", "BigDecimal", "原币不换算"])
    wb.save(str(xlsx_path))

    results, combined = parse_attachments_batch([docx_path, xlsx_path], tmp_path / "out")
    assert all(r.ok for r in results)
    assert "功能需求" in Path(results[0].markdown_path).read_text(encoding="utf-8")
    assert "winbidAtYuan" in Path(results[1].markdown_path).read_text(encoding="utf-8")
    assert "spec.docx" in combined and "fields.xlsx" in combined


def test_parse_minimal_pdf_and_truncation_budget(tmp_path: Path) -> None:
    # 构造一个最小合法单页文本 PDF（零外部依赖生成）
    pdf_path = tmp_path / "sample.pdf"
    content = b"BT /F1 12 Tf 72 720 Td (Hello Autodeme PDF) Tj ET"
    objects = [
        b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n",
        b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n",
        b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>endobj\n",
        b"4 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj\n",
        f"5 0 obj<< /Length {len(content)} >>stream\n".encode("ascii")
        + content
        + b"\nendstream endobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    pdf_path.write_bytes(bytes(buf))

    res = parse_attachment(pdf_path, tmp_path / "out", max_digest_chars=600)
    assert res.ok is True
    assert res.markdown_path is not None
    assert "Hello Autodeme PDF" in Path(res.markdown_path).read_text(encoding="utf-8")
    assert len(res.digest_md) <= 600


def test_parse_legacy_doc_fails_loudly_without_soffice(tmp_path: Path, monkeypatch) -> None:
    import shutil

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    doc_path = tmp_path / "old.doc"
    doc_path.write_bytes(b"fake binary doc")
    res = parse_attachment(doc_path, tmp_path / "out")
    assert res.ok is False
    assert res.error is not None
    assert ".docx" in res.error


def test_parse_large_script_html_emits_prototype_warnings(tmp_path: Path) -> None:
    html_file = tmp_path / "proto.html"
    big_js = "const x = 1;\n" * 2000  # > 20 KB
    html_file.write_text(
        f"<html><head><title>原型页</title></head><body><h1>投标管理</h1><script>{big_js}</script></body></html>",
        encoding="utf-8",
    )
    res = parse_attachment(html_file, tmp_path / "out")
    assert res.ok is True
    assert any("内联 <script>" in w for w in res.warnings)
    assert any("不可直接照搬原型" in w for w in res.warnings)
