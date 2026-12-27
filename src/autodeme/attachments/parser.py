"""需求阶段多格式附件确定性预解析器（PDF / DOCX / XLSX / XLS / HTML / Markdown / TXT）。

设计公理：
1. 原件与完整转换后的 `.md` 落盘为只读 L0 事实文件，绝不直接整篇内联进 Prompt；
2. 注入 `req` 节点的是受字符预算约束的 L1 精简摘要（含路径、标题大纲、表结构与前 N 字符）；
3. 失败不静默：不支持的旧二进制 `.doc` 在缺少 LibreOffice 时明确报错引导另存为 `.docx`。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from pydantic import BaseModel, Field

DEFAULT_DIGEST_MAX_CHARS = 2400
MAX_EXCEL_ROWS_PER_SHEET = 200
MAX_EXCEL_COLS_PER_SHEET = 30


class ParsedAttachment(BaseModel):
    """单个附件的 L0→L1 预解析结果。"""

    ok: bool = True
    source_name: str
    source_ext: str
    size_bytes: int = 0
    raw_path: str
    markdown_path: str | None = None
    markdown_chars: int = 0
    markdown_lines: int = 0
    toc: list[str] = Field(default_factory=list)
    digest_md: str = ""
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", Path(name).name).strip("_")
    return cleaned or "attachment"


def _extract_toc(markdown_text: str, max_items: int = 12) -> list[str]:
    toc: list[str] = []
    for line in markdown_text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            toc.append(s[:80])
            if len(toc) >= max_items:
                break
    return toc


def _compact_markdown(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").splitlines()]
    compacted: list[str] = []
    blank_count = 0
    for line in lines:
        if not line.strip():
            blank_count += 1
            if blank_count <= 1:
                compacted.append("")
        else:
            blank_count = 0
            compacted.append(line)
    return "\n".join(compacted).strip()


def _convert_html_to_md(raw_bytes: bytes) -> tuple[str, list[str]]:
    """清洗 HTML 噪音（script/style/svg/iframe/注释/data: 资源）并保留语义标题/列表/表格/链接。"""
    from bs4 import BeautifulSoup, Comment
    from markdownify import markdownify as md_convert

    html = raw_bytes.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    warnings: list[str] = []

    for comment in soup.find_all(string=lambda t: isinstance(t, Comment)):
        comment.extract()

    # 统计内联 <script> 体积，若为重度交互原型 HTML 则在 L1 摘要显式提示按需查原件
    script_chars = sum(len(s.get_text()) for s in soup.find_all("script"))
    if script_chars > 20_000:
        script_kb = round(script_chars / 1024)
        warnings.append(
            f"此 HTML 含约 {script_kb} KB 内联 <script> 逻辑，"
            "动态弹窗/枚举/规则请按需在 raw 原件中检索 Read"
        )
        warnings.append(
            "原型 HTML 仅用于理清交互与业务诉求；"
            "字典值、枚举与状态转换必须以真实代码库设计为准，不可直接照搬原型"
        )

    for tag in soup.find_all(["script", "style", "noscript", "svg", "canvas", "iframe"]):
        tag.decompose()
    for tag in soup.find_all(href=True):
        href = str(tag.get("href", "")).strip().lower()
        if href.startswith(("javascript:", "data:")):
            del tag["href"]
    for img in soup.find_all("img"):
        src = str(img.get("src", "")).strip().lower()
        if src.startswith("data:") and len(src) > 128:
            img["src"] = "[inlined-data-image-omitted]"

    title_text = soup.title.get_text(strip=True) if soup.title else ""
    body_html = str(soup.body or soup)
    converted = _compact_markdown(md_convert(body_html, heading_style="ATX"))
    if title_text and not converted.startswith("# "):
        converted = f"# {title_text}\n\n{converted}".strip()
    if not converted:
        warnings.append("HTML 清洗后未提取到有效正文内容")
    return converted, warnings


def _convert_pdf_to_md(file_path: Path) -> tuple[str, list[str]]:
    from pypdf import PdfReader

    reader = PdfReader(str(file_path))
    parts: list[str] = []
    warnings: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            parts.append(f"## Page {idx}\n\n{text}")
    if not parts:
        warnings.append("未从 PDF 中提取到文本，可能是扫描件（needs_ocr）")
    return _compact_markdown("\n\n".join(parts)), warnings


def _convert_docx_to_md(file_path: Path) -> tuple[str, list[str]]:
    from docx import Document

    doc = Document(str(file_path))
    parts: list[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style_name = (para.style.name if para.style else "") or ""
        if style_name.lower().startswith("heading"):
            m = re.search(r"(\d+)", style_name)
            level = min(6, max(1, int(m.group(1)))) if m else 2
            parts.append(f"{'#' * level} {text}")
        else:
            parts.append(text)

    for tbl_idx, table in enumerate(doc.tables, start=1):
        rows = [[c.text.replace("\n", " ").strip() for c in row.cells] for row in table.rows]
        if not rows:
            continue
        header = rows[0]
        md_rows = [
            f"### Table {tbl_idx}",
            "| " + " | ".join(header) + " |",
            "| " + " | ".join("---" for _ in header) + " |",
        ]
        for r in rows[1:]:
            md_rows.append("| " + " | ".join(r) + " |")
        parts.append("\n".join(md_rows))

    return _compact_markdown("\n\n".join(parts)), []


def _format_cell(val: object) -> str:
    if val is None:
        return ""
    return str(val).replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()


def _convert_xlsx_to_md(file_path: Path) -> tuple[str, list[str]]:
    import openpyxl

    wb = openpyxl.load_workbook(str(file_path), read_only=True, data_only=True)
    parts: list[str] = []
    warnings: list[str] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows: list[list[str]] = []
            truncated = False
            for r_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if r_idx > MAX_EXCEL_ROWS_PER_SHEET:
                    truncated = True
                    break
                cells = [_format_cell(c) for c in row[:MAX_EXCEL_COLS_PER_SHEET]]
                if any(cells):
                    rows.append(cells)
            if not rows:
                continue
            width = max(len(r) for r in rows)
            norm = [r + [""] * (width - len(r)) for r in rows]
            md_lines = [
                f"## Sheet: {sheet_name}",
                "| " + " | ".join(norm[0]) + " |",
                "| " + " | ".join("---" for _ in range(width)) + " |",
            ]
            for r in norm[1:]:
                md_lines.append("| " + " | ".join(r) + " |")
            if truncated:
                warnings.append(f"Sheet '{sheet_name}' 超过 {MAX_EXCEL_ROWS_PER_SHEET} 行，已截断")
                md_lines.append(f"\n> （已截断：仅保留前 {MAX_EXCEL_ROWS_PER_SHEET} 行）")
            parts.append("\n".join(md_lines))
    finally:
        wb.close()
    return _compact_markdown("\n\n".join(parts)), warnings


def _convert_xls_to_md(file_path: Path) -> tuple[str, list[str]]:
    import xlrd

    wb = xlrd.open_workbook(str(file_path))
    parts: list[str] = []
    warnings: list[str] = []
    for sheet in wb.sheets():
        row_limit = min(sheet.nrows, MAX_EXCEL_ROWS_PER_SHEET)
        col_limit = min(sheet.ncols, MAX_EXCEL_COLS_PER_SHEET)
        if sheet.nrows > MAX_EXCEL_ROWS_PER_SHEET:
            warnings.append(f"Sheet '{sheet.name}' 超过 {MAX_EXCEL_ROWS_PER_SHEET} 行，已截断")
        rows: list[list[str]] = []
        for r in range(row_limit):
            vals = [_format_cell(sheet.cell_value(r, c)) for c in range(col_limit)]
            if any(vals):
                rows.append(vals)
        if not rows:
            continue
        md_lines = [
            f"## Sheet: {sheet.name}",
            "| " + " | ".join(rows[0]) + " |",
            "| " + " | ".join("---" for _ in range(col_limit)) + " |",
        ]
        for r in rows[1:]:
            md_lines.append("| " + " | ".join(r) + " |")
        parts.append("\n".join(md_lines))
    return _compact_markdown("\n\n".join(parts)), warnings


def _convert_legacy_doc_to_md(file_path: Path) -> tuple[str, list[str]]:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise RuntimeError(
            "不支持直接解析旧版二进制 .doc，且本机未检测到 LibreOffice (soffice)；"
            "请先将文件另存为 .docx 后重试。"
        )
    with tempfile.TemporaryDirectory() as tmp_dir:
        completed = subprocess.run(
            [soffice, "--headless", "--convert-to", "docx", "--outdir", tmp_dir, str(file_path)],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        converted = Path(tmp_dir) / f"{file_path.stem}.docx"
        if completed.returncode != 0 or not converted.is_file():
            raise RuntimeError(
                f"LibreOffice 转换 .doc 失败（exit={completed.returncode}）："
                f"{(completed.stderr or completed.stdout).strip()[:200]}"
            )
        return _convert_docx_to_md(converted)


def _build_digest_md(
    source_name: str,
    size_bytes: int,
    raw_path: Path,
    md_path: Path,
    md_text: str,
    toc: list[str],
    warnings: list[str],
    *,
    max_chars: int = DEFAULT_DIGEST_MAX_CHARS,
) -> str:
    line_count = len(md_text.splitlines()) if md_text else 0
    header = [
        f"### 附件：{source_name}（{size_bytes} bytes）",
        f"- 原件路径（只读）：`{raw_path}`",
        f"- Markdown 全文路径（只读，{line_count} 行 / {len(md_text)} 字符）：`{md_path}`",
    ]
    if toc:
        header.append("- 目录大纲：" + " / ".join(toc[:8]))
    if warnings:
        header.append("- 提示：" + "；".join(warnings))
    header.append("")

    prefix = "\n".join(header)
    remaining = max(0, max_chars - len(prefix) - 40)
    if len(md_text) > remaining:
        preview = (
            md_text[:remaining].rstrip() + "\n…（已截断，请按需用 Read 读取上方 Markdown 路径）"
        )
    else:
        preview = md_text
    return (prefix + preview).strip()


def parse_attachment(
    source_path: str | Path,
    output_dir: str | Path,
    *,
    max_digest_chars: int = DEFAULT_DIGEST_MAX_CHARS,
) -> ParsedAttachment:
    """将单个需求附件复制为只读原件并确定性转换为 `.md` 与 L1 精简摘要。"""
    src = Path(source_path).resolve(strict=False)
    out_root = Path(output_dir).resolve(strict=False)
    raw_dir = out_root / "raw"
    md_dir = out_root / "parsed"
    raw_dir.mkdir(parents=True, exist_ok=True)
    md_dir.mkdir(parents=True, exist_ok=True)

    safe_name = _safe_filename(src.name)
    ext = src.suffix.lower()
    if not src.is_file():
        return ParsedAttachment(
            ok=False,
            source_name=src.name,
            source_ext=ext,
            raw_path=str(src),
            error=f"附件不存在: {src}",
        )

    raw_bytes = src.read_bytes()
    raw_dest = raw_dir / safe_name
    raw_dest.write_bytes(raw_bytes)
    size_bytes = len(raw_bytes)

    try:
        if ext in (".html", ".htm"):
            md_text, warnings = _convert_html_to_md(raw_bytes)
        elif ext == ".pdf":
            md_text, warnings = _convert_pdf_to_md(raw_dest)
        elif ext == ".docx":
            md_text, warnings = _convert_docx_to_md(raw_dest)
        elif ext == ".xlsx":
            md_text, warnings = _convert_xlsx_to_md(raw_dest)
        elif ext == ".xls":
            md_text, warnings = _convert_xls_to_md(raw_dest)
        elif ext == ".doc":
            md_text, warnings = _convert_legacy_doc_to_md(raw_dest)
        elif ext in (".md", ".txt", ".csv", ".json"):
            md_text = _compact_markdown(raw_bytes.decode("utf-8", errors="replace"))
            warnings = []
        else:
            return ParsedAttachment(
                ok=False,
                source_name=src.name,
                source_ext=ext,
                size_bytes=size_bytes,
                raw_path=str(raw_dest),
                error=f"暂不支持解析的附件格式: {ext or '(无扩展名)'}",
            )
    except Exception as exc:
        return ParsedAttachment(
            ok=False,
            source_name=src.name,
            source_ext=ext,
            size_bytes=size_bytes,
            raw_path=str(raw_dest),
            error=str(exc),
        )

    md_dest = md_dir / f"{safe_name}.md"
    md_dest.write_text(md_text, encoding="utf-8")
    toc = _extract_toc(md_text)
    digest = _build_digest_md(
        src.name,
        size_bytes,
        raw_dest,
        md_dest,
        md_text,
        toc,
        warnings,
        max_chars=max_digest_chars,
    )
    return ParsedAttachment(
        ok=True,
        source_name=src.name,
        source_ext=ext,
        size_bytes=size_bytes,
        raw_path=str(raw_dest),
        markdown_path=str(md_dest),
        markdown_chars=len(md_text),
        markdown_lines=len(md_text.splitlines()) if md_text else 0,
        toc=toc,
        digest_md=digest,
        warnings=warnings,
    )


def parse_attachments_batch(
    source_paths: list[str | Path],
    output_dir: str | Path,
    *,
    per_file_digest_chars: int = DEFAULT_DIGEST_MAX_CHARS,
) -> tuple[list[ParsedAttachment], str]:
    """批量预解析附件，返回单件结果列表与合并后的 L1 附件摘要 Markdown。"""
    results = [
        parse_attachment(p, output_dir, max_digest_chars=per_file_digest_chars)
        for p in source_paths
    ]
    blocks = [
        r.digest_md if r.ok else f"### 附件：{r.source_name}（解析失败）\n- {r.error}"
        for r in results
    ]
    return results, "\n\n".join(blocks)
