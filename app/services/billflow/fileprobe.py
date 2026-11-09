"""Inspect a file's real contents before trusting its name.

A statement can arrive as ``statement.pdf`` that is really a ZIP, or as
``.xlsx`` that is really CSV. Choosing a reader from the extension is how you
get a PDF parser fed a ZIP archive, so the type is decided from magic bytes
first and the extension is demoted to a claim that is checked.

The same pass collects the container-level evidence the integrity audit needs:
PDF objects that can execute or auto-run, incremental updates and edit
timestamps, macro payloads and external links in Office archives, archive
expansion ratios, and spreadsheet formula injection in text exports.

Limits are deliberate: only the first megabytes are scanned, byte patterns are
matched on uncompressed parts of the file, and anything ambiguous is reported
as ``unknown`` rather than guessed.
"""

from __future__ import annotations

import re
import zipfile
from io import BytesIO
from typing import Any, Dict, List, Optional

#: Bytes scanned for structural signals. Large enough for trailers and object
#: dictionaries, small enough to keep an upload cheap to inspect.
_PROBE_LIMIT = 8 * 1024 * 1024

_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"%PDF", "pdf"),
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "ole"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"II*\x00", "tiff"),
    (b"MM\x00*", "tiff"),
    (b"BM", "bmp"),
)

#: What a correct file of each extension must actually be.
_EXPECTED: Dict[str, tuple[str, ...]] = {
    ".pdf": ("pdf",),
    ".xlsx": ("zip",),
    ".xlsm": ("zip",),
    ".docx": ("zip",),
    ".docm": ("zip",),
    ".pptx": ("zip",),
    ".xls": ("ole",),
    ".doc": ("ole",),
    ".png": ("png",),
    ".jpg": ("jpeg",),
    ".jpeg": ("jpeg",),
    ".gif": ("gif",),
    ".tif": ("tiff",),
    ".tiff": ("tiff",),
    ".bmp": ("bmp",),
    ".csv": ("text",),
    ".txt": ("text",),
    ".tsv": ("text",),
}

#: Human labels used in findings.
_TYPE_LABELS = {
    "pdf": "a PDF document",
    "zip": "a ZIP/Office archive",
    "ole": "a legacy Office file",
    "png": "a PNG image",
    "jpeg": "a JPEG image",
    "gif": "a GIF image",
    "tiff": "a TIFF image",
    "bmp": "a BMP image",
    "text": "plain text",
    "unknown": "an unrecognised format",
}

_PDF_DATE_RE = re.compile(rb"/(CreationDate|ModDate)\s*\(D:(\d{14})")
_PDF_INFO_RE = re.compile(rb"/(Producer|Creator)\s*\(([^)]{0,120})\)")
_CSV_FORMULA_RE = re.compile(r"^\s*[=+@]")


def _looks_like_text(content: bytes) -> bool:
    """True when the payload decodes as text with no binary control bytes."""
    sample = content[:8192]
    if not sample:
        return False
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        try:
            sample.decode("gb18030")
        except UnicodeDecodeError:
            # Latin-1 always decodes; judge by the control-character ratio.
            control = sum(1 for byte in sample if byte < 9 or 13 < byte < 32)
            return control / max(len(sample), 1) < 0.02
    return True


def sniff_type(content: bytes) -> str:
    """Identify the real container type from magic bytes."""
    head = content[:64]
    for magic, name in _MAGIC:
        if head.startswith(magic):
            return name
    if _looks_like_text(content):
        return "text"
    return "unknown"


def _pdf_signals(content: bytes) -> List[Dict[str, Any]]:
    signals: List[Dict[str, Any]] = []
    body = content[:_PROBE_LIMIT]

    def add(code: str, severity: str, count: int, message: str, message_zh: str, detail: str = "") -> None:
        signals.append(
            {
                "code": code,
                "severity": severity,
                "count": count,
                "message": message,
                "message_zh": message_zh,
                "detail": detail,
            }
        )

    javascript = body.count(b"/JavaScript") + body.count(b"/JS")
    if javascript:
        add(
            "pdf_javascript",
            "critical",
            int(javascript),
            "The PDF contains JavaScript, which a bank statement never needs.",
            "该 PDF 包含 JavaScript，正规账单不会包含。",
            "Embedded script can alter what is displayed when the file is opened.",
        )

    auto = body.count(b"/OpenAction") + body.count(b"/AA") + body.count(b"/Launch")
    if auto:
        add(
            "pdf_auto_action",
            "high",
            int(auto),
            "The PDF defines an action that runs automatically when opened.",
            "该 PDF 定义了打开时自动执行的动作。",
            "Open actions are a common delivery mechanism for malicious payloads.",
        )

    embedded = body.count(b"/EmbeddedFile") + body.count(b"/Filespec")
    if embedded:
        add(
            "pdf_embedded_file",
            "high",
            int(embedded),
            "The PDF carries embedded files.",
            "该 PDF 内嵌了附件文件。",
            "Attachments inside a statement are unexpected and can hide executables.",
        )

    if b"/Encrypt" in body:
        add(
            "pdf_encrypted",
            "info",
            1,
            "The PDF is encrypted.",
            "该 PDF 已加密。",
            "Encrypted documents may need a password before their text can be read.",
        )

    eof_markers = body.count(b"%%EOF")
    if eof_markers > 1:
        add(
            "pdf_incremental_updates",
            "medium",
            int(eof_markers - 1),
            f"The PDF was saved {eof_markers - 1} time(s) after it was created.",
            f"该 PDF 在生成后被追加保存了 {eof_markers - 1} 次。",
            "Incremental updates are normal in editing software and rare in a statement export.",
        )

    dates = {key.decode(): value.decode() for key, value in _PDF_DATE_RE.findall(body)}
    creation, modified = dates.get("CreationDate"), dates.get("ModDate")
    if creation and modified and modified > creation:
        add(
            "pdf_modified_after_creation",
            "medium",
            1,
            "The PDF was modified after it was created.",
            "该 PDF 在生成之后被修改过。",
            f"Creation {creation[:8]} 00:00, modification {modified[:8]} 00:00.",
        )

    info = {
        key.decode(): value.decode("latin-1", "replace").strip()
        for key, value in _PDF_INFO_RE.findall(body)
    }
    if info:
        signals.append(
            {
                "code": "pdf_producer_info",
                "severity": "info",
                "count": len(info),
                "message": "PDF producer metadata: "
                + ", ".join(f"{key}={value}" for key, value in info.items()),
                "message_zh": "PDF 生成工具信息："
                + "、".join(f"{key}={value}" for key, value in info.items()),
                "detail": "Recorded for reference; a statement exported by an unusual tool is not by itself a problem.",
            }
        )
    return signals


def _zip_signals(content: bytes, extension: str) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    signals: List[Dict[str, Any]] = []
    info: Dict[str, Any] = {}
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            names = archive.namelist()
            info["entries"] = len(names)
            total = sum(item.file_size for item in archive.infolist())
            info["uncompressed_bytes"] = total
            if total > 200 * 1024 * 1024 or (
                total > 20 * 1024 * 1024 and total > max(len(content), 1) * 200
            ):
                signals.append(
                    {
                        "code": "archive_bomb",
                        "severity": "high",
                        "count": 1,
                        "message": "The archive expands to far more data than its size suggests.",
                        "message_zh": "该压缩包解压后的大小远超其文件体积。",
                        "detail": f"{total:,} bytes uncompressed from {len(content):,} bytes.",
                    }
                )
            if any(name.endswith("vbaProject.bin") for name in names):
                signals.append(
                    {
                        "code": "macro_enabled",
                        "severity": "high",
                        "count": 1,
                        "message": "The workbook or document contains VBA macros.",
                        "message_zh": "该表格或文档包含 VBA 宏。",
                        "detail": "Macros are never needed to read a statement and can execute code.",
                    }
                )
            if any("externalLinks" in name for name in names):
                signals.append(
                    {
                        "code": "external_links",
                        "severity": "high",
                        "count": 1,
                        "message": "The workbook links to an external file.",
                        "message_zh": "该表格引用了外部文件。",
                        "detail": "External links can make the displayed values depend on another source.",
                    }
                )
            if extension in (".docm", ".xlsm", ".pptm"):
                signals.append(
                    {
                        "code": "macro_capable_format",
                        "severity": "medium",
                        "count": 1,
                        "message": "The file uses a macro-enabled format.",
                        "message_zh": "该文件使用了启用宏的格式。",
                        "detail": "A statement does not need a macro-enabled container.",
                    }
                )
    except zipfile.BadZipFile:
        signals.append(
            {
                "code": "corrupt_archive",
                "severity": "high",
                "count": 1,
                "message": "The archive is corrupt or truncated.",
                "message_zh": "该压缩包已损坏或被截断。",
                "detail": "Content may have been removed after the file was produced.",
            }
        )
    return signals, info


def _text_signals(content: bytes) -> List[Dict[str, Any]]:
    signals: List[Dict[str, Any]] = []
    try:
        text = content[:_PROBE_LIMIT].decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = content[:_PROBE_LIMIT].decode("gb18030")
        except UnicodeDecodeError:
            text = content[:_PROBE_LIMIT].decode("latin-1", "replace")

    formula_cells = 0
    for line in text.splitlines()[:5000]:
        # Every cell, not just the first column: a payload is just as likely to
        # sit in a description or a reference field as in column A.
        for cell in line.split(","):
            value = cell.strip().strip('"').strip()
            if value and _CSV_FORMULA_RE.match(value):
                formula_cells += 1
    if formula_cells:
        signals.append(
            {
                "code": "csv_formula_injection",
                "severity": "high",
                "count": formula_cells,
                "message": f"{formula_cells} cell(s) start with a character that spreadsheets execute as a formula.",
                "message_zh": f"有 {formula_cells} 个单元格以可被表格软件当作公式执行的字符开头。",
                "detail": "Values leading with =, + or @ are evaluated on open; the text is kept verbatim here.",
            }
        )
    return signals


def probe_file(filename: str, content: bytes) -> Dict[str, Any]:
    """Return the container facts and security signals for an upload.

    Never raises: a probe failure degrades to ``unknown`` so the import can
    still proceed and report the problem, rather than rejecting the upload with
    no explanation.
    """
    extension = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    sniffed = sniff_type(content or b"")
    expected = _EXPECTED.get(extension)
    mismatch = bool(expected and sniffed != "unknown" and sniffed not in expected)

    signals: List[Dict[str, Any]] = []
    metadata: Dict[str, Any] = {}
    if sniffed == "pdf":
        signals += _pdf_signals(content)
        dates = {key.decode(): value.decode() for key, value in _PDF_DATE_RE.findall(content[:_PROBE_LIMIT])}
        metadata = {
            "creation_date": dates.get("CreationDate"),
            "mod_date": dates.get("ModDate"),
            "info": {
                key.decode(): value.decode("latin-1", "replace").strip()
                for key, value in _PDF_INFO_RE.findall(content[:_PROBE_LIMIT])
            },
        }
    elif sniffed == "zip":
        zip_signals, zip_info = _zip_signals(content, extension)
        signals += zip_signals
        metadata = zip_info
    elif sniffed == "text":
        signals += _text_signals(content)

    return {
        "declared_extension": extension or None,
        "sniffed_type": sniffed,
        "sniffed_label": _TYPE_LABELS.get(sniffed, sniffed),
        "expected_types": list(expected or ()),
        "type_mismatch": mismatch,
        "size_bytes": len(content or b""),
        "metadata": metadata,
        "security_signals": signals,
    }


def reader_extension(filename: str, content: bytes) -> tuple[str, Dict[str, Any]]:
    """Choose the reader extension from the real content type.

    A ``.pdf`` that is really CSV is read as CSV: the extension is evidence
    about intent, not about content. A genuinely unknown container keeps the
    declared extension so the caller can produce a useful error.
    """
    info = probe_file(filename, content)
    declared = info["declared_extension"]
    sniffed = info["sniffed_type"]

    if not info["type_mismatch"]:
        return declared or ".bin", info
    if sniffed == "text":
        return ".txt", info
    if sniffed in ("zip", "ole"):
        # Office families are not interchangeable, but the declared extension
        # still names which one to try; the mismatch is reported by the audit.
        return declared or ".bin", info
    if sniffed in ("pdf", "png", "jpeg", "gif", "tiff", "bmp"):
        return "." + sniffed, info
    return declared or ".bin", info


__all__ = ["probe_file", "reader_extension", "sniff_type"]
