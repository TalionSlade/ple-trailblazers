"""Basic structural validators for deliverable file formats (verification V1).

Each validator takes a file's bytes and returns a list of `Issue`s; an empty
list means "no structural problem found". Validators only look at structure
(magic bytes, trailers, parseability, non-empty content). They say nothing about
whether the engineering content is correct.

Standard library only: the serve container installs nothing but `websockets`.
Messages never quote file content, because task content must not be logged.
"""

from __future__ import annotations

import ast
import csv
import dataclasses
import io
import json
import re
from typing import Callable
import xml.etree.ElementTree as ET
import zipfile
import zlib

ERROR, WARNING, INFO = "error", "warning", "info"
# Largest XML part parsed whole (guards against zip bombs and slow parses).
MAX_XML_BYTES = 20 << 20
# Bytes at the start and end of a file inspected for signatures and trailers.
HEAD, TAIL = 1024, 2048
# PDF readers accept trailing bytes after %%EOF, so look further back for it.
PDF_TAIL = 8192
# Limits that keep validation cheap enough not to stall the event loop (the
# parsers hold the GIL). Over a limit, a file is reported unchecked.
MAX_UNCOMPRESSED_BYTES = 1 << 30  # total size of a zip's members
MAX_ZIP_MEMBERS = 10_000
SIZE_LIMITS = {"py": 1 << 20, "xml": 5 << 20, "svg": 5 << 20, "ipynb": 5 << 20}


# Issue codes meaning "this file was not (fully) checked". A file with one of
# them, and no error, can never count as verified.
UNCHECKED_CODES = frozenset(
    {
        "partial_read",
        "too_large_to_check",
        "validator_error",
        "no_validator",
        "not_inspected",
        "stat_unavailable",
    }
)


@dataclasses.dataclass
class Issue:
  """One finding about a file."""

  severity: str  # ERROR, WARNING or INFO
  code: str
  message: str


def _err(code: str, message: str) -> Issue:
  return Issue(ERROR, code, message)


def _warn(code: str, message: str) -> Issue:
  return Issue(WARNING, code, message)


def _info(code: str, message: str) -> Issue:
  return Issue(INFO, code, message)


def _decode(data: bytes, truncated: bool = False) -> tuple[str | None, list[Issue]]:
  """Decodes text, preferring UTF-8; returns `(None, issues)` for binary data."""
  if b"\x00" in data:  # memchr over the whole file, not just its start
    return None, [_err("binary_content", "a text format but the file holds NUL bytes")]
  if truncated:
    data = data[:-3]  # a partial read may cut a multi-byte character
  try:
    return data.decode("utf-8-sig"), []
  except UnicodeDecodeError:
    return data.decode("latin-1"), [
        _warn("not_utf8", "the file is not valid UTF-8 (read as Latin-1)")
    ]


def _truncated_note(truncated: bool) -> list[Issue]:
  if not truncated:
    return []
  return [_info("partial_read", "over 10 MB: only the first 10 MB were checked")]


def validate_pdf(data: bytes, truncated: bool) -> list[Issue]:
  if b"%PDF-" not in data[:HEAD]:
    return [_err("bad_signature", "no %PDF- header; not a PDF")]
  issues = _truncated_note(truncated)
  if not truncated:
    tail = data[-PDF_TAIL:]
    if b"%%EOF" not in tail:
      issues.append(_err("truncated_file", "no %%EOF trailer; the PDF looks cut off"))
    elif b"startxref" not in tail:
      issues.append(_warn("no_startxref", "no startxref near the end of the PDF"))
  return issues


def _xml_part(zf: zipfile.ZipFile, name: str, issues: list[Issue]):
  """Parses one XML member of an Office zip; appends issues and returns the root."""
  try:
    info = zf.getinfo(name)
  except KeyError:
    issues.append(_err("missing_part", f"the package has no {name}"))
    return None
  if info.file_size > MAX_XML_BYTES:
    issues.append(_info("part_too_large", f"{name} is too large to parse"))
    return None
  try:
    return ET.fromstring(zf.read(name))
  except ET.ParseError:
    issues.append(_err("bad_xml", f"{name} is not well-formed XML"))
    return None


def _open_zip(data: bytes, truncated: bool) -> tuple[zipfile.ZipFile | None, list[Issue]]:
  if truncated:
    return None, [
        _info("partial_read", "over 10 MB: the archive was not opened")
    ]
  try:
    zf = zipfile.ZipFile(io.BytesIO(data))
  except zipfile.BadZipFile:
    return None, [_err("bad_zip", "not a valid zip archive (Office files are zips)")]
  infos = zf.infolist()
  if (
      len(infos) > MAX_ZIP_MEMBERS
      or sum(i.file_size for i in infos) > MAX_UNCOMPRESSED_BYTES
  ):
    return None, [_info("too_large_to_check", "the archive expands too far to check")]
  if zf.testzip() is not None:  # the member's name comes from the file: not logged
    return None, [_err("corrupt_zip", "a zip member fails its CRC check")]
  return zf, []


_CELL = re.compile(rb"<c(?:\s[^>]*)?>")


def _has_cell(zf: zipfile.ZipFile, name: str) -> bool:
  """True if a worksheet holds a `<c ...>` element with content (not `<c/>`)."""
  if zf.getinfo(name).file_size > MAX_XML_BYTES:
    return True  # too large to scan; assume it has content
  return any(
      not m.group().endswith(b"/>") for m in _CELL.finditer(zf.read(name))
  )


def validate_xlsx(data: bytes, truncated: bool) -> list[Issue]:
  zf, issues = _open_zip(data, truncated)
  if zf is None:
    return issues
  names = set(zf.namelist())
  if "[Content_Types].xml" not in names:
    issues.append(_err("missing_part", "the package has no [Content_Types].xml"))
  root = _xml_part(zf, "xl/workbook.xml", issues)
  if root is not None:
    sheets = [e for e in root.iter() if e.tag.endswith("}sheet") or e.tag == "sheet"]
    if not sheets:
      issues.append(_err("no_sheets", "the workbook has no sheets"))
  worksheets = sorted(
      n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml")
  )
  if root is not None and not worksheets:
    issues.append(_err("no_sheets", "the workbook has no worksheet parts"))
  elif worksheets and not any(_has_cell(zf, n) for n in worksheets):
    issues.append(_err("empty_content", "every worksheet is empty (no cells)"))
  return issues


def validate_docx(data: bytes, truncated: bool) -> list[Issue]:
  zf, issues = _open_zip(data, truncated)
  if zf is None:
    return issues
  if "[Content_Types].xml" not in zf.namelist():
    issues.append(_err("missing_part", "the package has no [Content_Types].xml"))
  root = _xml_part(zf, "word/document.xml", issues)
  if root is not None and not any(
      e.tag.endswith("}t") and (e.text or "").strip() for e in root.iter()
  ):
    issues.append(_warn("no_text", "the document contains no text"))
  return issues


def validate_pptx(data: bytes, truncated: bool) -> list[Issue]:
  zf, issues = _open_zip(data, truncated)
  if zf is None:
    return issues
  if "[Content_Types].xml" not in zf.namelist():
    issues.append(_err("missing_part", "the package has no [Content_Types].xml"))
  _xml_part(zf, "ppt/presentation.xml", issues)
  if not any(re.fullmatch(r"ppt/slides/slide\d+\.xml", n) for n in zf.namelist()):
    issues.append(_err("no_slides", "the presentation has no slides"))
  return issues


def validate_zip(data: bytes, truncated: bool) -> list[Issue]:
  _, issues = _open_zip(data, truncated)
  return issues


def _scan_csv(data: bytes, delimiter: str, encoding: str, complete: bool):
  """Streams the rows of `data` without keeping them.

  Returns:
    `(rows, nonblank_rows, distinct_row_widths)`. The last row is left out of
    the widths when `complete` is false, since a partial read may have cut it.
  """
  stream = io.TextIOWrapper(io.BytesIO(data), encoding=encoding, newline="")
  rows = nonblank = 0
  widths: set[int] = set()
  last = None
  for row in csv.reader(stream, delimiter=delimiter, strict=True):
    if not row:
      continue
    rows += 1
    nonblank += any(cell.strip() for cell in row)
    if last is not None:
      widths.add(last)
    last = len(row)
  if complete and last is not None:
    widths.add(last)
  return rows, nonblank, widths


def validate_csv(data: bytes, truncated: bool, delimiter: str = ",") -> list[Issue]:
  if b"\x00" in data:
    return [_err("binary_content", "a text format but the file holds NUL bytes")]
  issues = _truncated_note(truncated)
  if truncated:
    data = data[:-3]  # a partial read may cut a multi-byte character
  try:
    try:
      scan = _scan_csv(data, delimiter, "utf-8-sig", not truncated)
    except UnicodeDecodeError:
      issues.append(_warn("not_utf8", "the file is not valid UTF-8 (read as Latin-1)"))
      scan = _scan_csv(data, delimiter, "latin-1", not truncated)
  except csv.Error:
    if truncated:
      return issues  # the cut may have split a quoted field
    return issues + [_err("bad_csv", "the file does not parse as delimited text")]
  rows, nonblank, widths = scan
  if not nonblank:
    return issues + [_err("empty_content", "the file has no non-blank rows")]
  if rows == 1:
    issues.append(_warn("header_only", "the file has a single row (header only?)"))
  if len(widths) > 1:
    issues.append(_warn("ragged_rows", "rows have differing numbers of columns"))
  return issues


def validate_tsv(data: bytes, truncated: bool) -> list[Issue]:
  return validate_csv(data, truncated, delimiter="\t")


def validate_json(data: bytes, truncated: bool) -> list[Issue]:
  text, issues = _decode(data, truncated)
  if text is None:
    return issues
  if truncated:
    return issues + _truncated_note(True)
  non_finite: list[str] = []
  try:
    value = json.loads(text, parse_constant=non_finite.append)
  except ValueError:
    return issues + [_err("bad_json", "the file is not valid JSON")]
  if non_finite:
    issues.append(
        _warn("non_finite_number", "contains NaN or Infinity, which strict JSON forbids")
    )
  if value in ({}, [], None, ""):
    issues.append(_warn("empty_content", "the JSON document is empty"))
  return issues


def validate_ipynb(data: bytes, truncated: bool) -> list[Issue]:
  issues = validate_json(data, truncated)
  if truncated or any(i.severity == ERROR for i in issues):
    return issues
  text, _ = _decode(data)
  doc = json.loads(text or "null")
  if not isinstance(doc, dict) or "cells" not in doc:
    issues.append(_err("bad_notebook", "the JSON has no 'cells'; not a notebook"))
  return issues


def validate_text(data: bytes, truncated: bool) -> list[Issue]:
  text, issues = _decode(data, truncated)
  if text is None:
    return issues
  issues += _truncated_note(truncated)
  if not text.strip():
    issues.append(_err("empty_content", "the file holds only whitespace"))
  return issues


def validate_html(data: bytes, truncated: bool) -> list[Issue]:
  issues = validate_text(data, truncated)
  if not any(i.severity == ERROR for i in issues) and b"<" not in data[:65536]:
    issues.append(_warn("no_markup", "the file contains no markup"))
  return issues


def validate_xml(data: bytes, truncated: bool) -> list[Issue]:
  if truncated:
    return _truncated_note(True)
  try:
    ET.fromstring(data)
  except ET.ParseError:
    return [_err("bad_xml", "the file is not well-formed XML")]
  return []


def validate_python(data: bytes, truncated: bool) -> list[Issue]:
  text, issues = _decode(data, truncated)
  if text is None or truncated:
    return issues + _truncated_note(truncated)
  try:
    ast.parse(text)
  except (SyntaxError, ValueError):
    issues.append(_err("syntax_error", "the Python file does not parse"))
  return issues


def validate_png(data: bytes, truncated: bool) -> list[Issue]:
  if not data.startswith(b"\x89PNG\r\n\x1a\n"):
    return [_err("bad_signature", "no PNG signature")]
  if (
      len(data) < 33
      or data[8:16] != b"\x00\x00\x00\rIHDR"
      or zlib.crc32(data[12:29]) != int.from_bytes(data[29:33], "big")
  ):
    return [_err("bad_header", "no valid IHDR chunk after the PNG signature")]
  issues = _truncated_note(truncated)
  if not truncated and b"IEND" not in data[-64:]:
    issues.append(_err("truncated_file", "no IEND chunk; the PNG looks cut off"))
  return issues


def validate_jpeg(data: bytes, truncated: bool) -> list[Issue]:
  if not data.startswith(b"\xff\xd8"):
    return [_err("bad_signature", "no JPEG signature")]
  issues = _truncated_note(truncated)
  if not truncated and b"\xff\xd9" not in data[-64:]:
    issues.append(_err("truncated_file", "no JPEG end marker; the image looks cut off"))
  return issues


def validate_svg(data: bytes, truncated: bool) -> list[Issue]:
  issues = validate_xml(data, truncated)
  if not issues and b"<svg" not in data[:HEAD * 8]:
    issues.append(_warn("no_svg_root", "no <svg element near the start"))
  return issues


def validate_ifc(data: bytes, truncated: bool) -> list[Issue]:
  if not data.lstrip()[:20].startswith(b"ISO-10303-21;"):
    return [_err("bad_signature", "an IFC (STEP) file starts with ISO-10303-21;")]
  issues = _truncated_note(truncated)
  head = data[: 1 << 20]
  for marker in (b"HEADER;", b"DATA;"):
    if marker not in head:
      issues.append(_err("missing_section", f"no {marker.decode()} section"))
  if not truncated and b"END-ISO-10303-21;" not in data[-TAIL:]:
    issues.append(_err("truncated_file", "no END-ISO-10303-21; trailer"))
  start = head.find(b"DATA;")
  if start >= 0 and not re.search(rb"^\s*#\d+\s*=", head[start:], re.M):
    issues.append(_warn("no_entities", "the DATA section holds no entity instances"))
  return issues


def validate_dxf(data: bytes, truncated: bool) -> list[Issue]:
  if data.startswith(b"AutoCAD Binary DXF"):
    return _truncated_note(truncated)
  text, issues = _decode(data, truncated)
  if text is None:
    return issues
  if "SECTION" not in text[:65536]:
    issues.append(_err("bad_signature", "no SECTION marker; not a DXF"))
  elif not truncated and "EOF" not in text[-TAIL:]:
    issues.append(_warn("no_eof", "no EOF marker at the end of the DXF"))
  return issues


def validate_dwg(data: bytes, truncated: bool) -> list[Issue]:
  if not re.match(rb"AC10\d\d", data[:6]):
    return [_err("bad_signature", "no AC10xx version signature; not a DWG")]
  return _truncated_note(truncated)


Validator = Callable[[bytes, bool], "list[Issue]"]

VALIDATORS: dict[str, Validator] = {
    "pdf": validate_pdf,
    "xlsx": validate_xlsx,
    "docx": validate_docx,
    "pptx": validate_pptx,
    "zip": validate_zip,
    "csv": validate_csv,
    "tsv": validate_tsv,
    "json": validate_json,
    "ipynb": validate_ipynb,
    "md": validate_text,
    "txt": validate_text,
    "html": validate_html,
    "xml": validate_xml,
    "py": validate_python,
    "png": validate_png,
    "jpg": validate_jpeg,
    "jpeg": validate_jpeg,
    "svg": validate_svg,
    "ifc": validate_ifc,
    "dxf": validate_dxf,
    "dwg": validate_dwg,
}


def validate(ext: str, data: bytes, truncated: bool = False) -> list[Issue] | None:
  """Runs the validator for `ext` (no dot, lower case).

  Returns:
    The issues found, or `None` when there is no validator for `ext`.
  """
  fn = VALIDATORS.get(ext)
  if fn is None:
    return None
  limit = SIZE_LIMITS.get(ext)
  if limit is not None and len(data) > limit:
    return [_info("too_large_to_check", f"over {limit >> 20} MB: not parsed")]
  return fn(data, truncated)
