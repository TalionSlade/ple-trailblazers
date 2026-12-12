"""Evidence collection from the deliverables themselves (verification V2).

Two layers, both pure functions of bytes (no I/O, no model):

1. `extract_document(path, ext, data, truncated)` turns a deliverable into a
   `Document`: an ordered list of `TextUnit`s (a heading, a paragraph, a table
   row, a spreadsheet row, a JSON leaf, ...), each with a locator such as
   `page 3`, `sheet 2 A5:C5`, `slide 4`, `table 1 row 2` or `line 17`.
2. `collect_evidence(requirement, documents)` finds the units that carry a
   requirement's key terms and grades them (`heading`, `numeric`, `colocated`,
   `mention`, ...).

The bytes come from V1 (`DeliverableVerifier.contents`): V2 never reads the task
container, so V1's workspace containment applies unchanged.

An extractor reports what it could not read, and the document's `status` says so:
`inspected` (all of it), `partial` (some units dropped, a part too large, a
truncated read, or text that could not be decoded), `unsupported` (no way to read
the content: images, DWG, scanned PDFs), `unreadable` or `not_retained`. Nothing
is ever claimed about content an extractor could not reach. The standard library
only, so a PDF reader here is best-effort: simple text streams, no fonts maps.
"""

from __future__ import annotations

import base64
import csv
import dataclasses
import io
import json
import math
import posixpath
import re
import zlib
from html.parser import HTMLParser
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from ple.verification.v1 import formats
from ple.verification.v2 import requirements as rq

MAX_UNITS = 50_000  # text units kept per document
MAX_UNIT_CHARS = 2000
MAX_PART_BYTES = 8 << 20  # largest XML part parsed (the zip is already size-capped)
MAX_EXCERPT_CHARS = 160
MAX_EVIDENCE_PER_REQUIREMENT = 5
PDF_MAX_STREAMS = 5000
PDF_MAX_EXPANDED = 30 << 20

INSPECTED, PARTIAL, UNSUPPORTED, UNREADABLE, NOT_RETAINED = (
    "inspected", "partial", "unsupported", "unreadable", "not_retained")

# Strengths of a piece of evidence, best first.
STRENGTH_RANK = {
    "numeric": 6,  # all terms together with a number (and the unit, if one was asked for)
    "reference": 6,  # a cited standard or code
    "heading": 5,  # the terms form a heading, a sheet name, a column header
    "colocated": 4,  # all terms together in one paragraph, row or cell
    "numeric_no_unit": 3,  # terms and a number together, but not the expected unit
    "mention": 1,  # some terms occur, but not together
    "structural": 6,  # a deliverable file that exists (from V1)
    "explicit_na": 2,  # an explicit "not applicable" next to the condition's terms
}


@dataclasses.dataclass
class TextUnit:
  text: str
  kind: str  # heading, body, cell, key, entity or meta
  locator: str  # content-free: "page 2", "sheet 1 A5:C5", "line 9", ...
  section: str = ""  # the nearest heading (content; kept out of the default log)


@dataclasses.dataclass
class Document:
  """The text units of one deliverable and how completely they were read."""

  path: str
  format: str
  status: str = INSPECTED
  source: str = "instruction"  # "final_message" for a file the agent only claimed
  units: list[TextUnit] = dataclasses.field(default_factory=list)
  notes: list[str] = dataclasses.field(default_factory=list)  # reason codes
  coverage: float | None = None  # share of the content that was readable, if known
  dropped_units: int = 0
  section: str = ""
  _tokens: list[list[str]] | None = dataclasses.field(default=None, repr=False)
  _inverted: dict[str, list[int]] | None = dataclasses.field(default=None, repr=False)

  def add(self, text: str, kind: str, locator: str) -> None:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
      return
    if len(self.units) >= MAX_UNITS:
      self.dropped_units += 1
      return
    if kind == "heading":
      self.section = text[:80]
    self.units.append(TextUnit(text[:MAX_UNIT_CHARS], kind, locator, self.section))

  def note(self, code: str, partial: bool = True) -> None:
    if code not in self.notes:
      self.notes.append(code)
    if partial and self.status == INSPECTED:
      self.status = PARTIAL

  def finish(self) -> Document:
    if self.dropped_units:
      self.note("units_dropped")
    return self

  def index(self) -> tuple[list[list[str]], dict[str, list[int]]]:
    if self._tokens is None:
      self._tokens = [_tokens(u.text) for u in self.units]
      inverted: dict[str, list[int]] = {}
      for i, toks in enumerate(self._tokens):
        for t in set(toks):
          inverted.setdefault(t, []).append(i)
      self._inverted = inverted
    return self._tokens, self._inverted  # type: ignore[return-value]

  def summary(self) -> dict[str, Any]:
    return {
        "path": self.path, "format": self.format, "status": self.status, "source": self.source,
        "units": len(self.units), "notes": list(self.notes), "coverage": self.coverage,
    }


def _tokens(text: str) -> list[str]:
  return [rq.stem(w) for w in re.findall(r"[A-Za-z]+|\d+", text.lower())]


# --- Extractors ---------------------------------------------------------------


def _decode(doc: Document, data: bytes, truncated: bool) -> str | None:
  if b"\x00" in data:
    doc.status = UNSUPPORTED
    doc.note("binary_content", partial=False)
    return None
  if truncated:
    data = data[:-3]
  try:
    return data.decode("utf-8-sig")
  except UnicodeDecodeError:
    doc.note("not_utf8")
    return data.decode("latin-1")


def _csv(doc: Document, data: bytes, truncated: bool, delimiter: str) -> None:
  text = _decode(doc, data, truncated)
  if text is None:
    return
  first, n = True, 0
  try:
    for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
      cells = [c.strip() for c in row]
      if not any(cells):
        continue
      n += 1
      doc.add(" | ".join(c for c in cells if c), "heading" if first else "cell", f"row {n}")
      first = False
  except csv.Error:
    doc.note("csv_error")


def _markdown(doc: Document, data: bytes, truncated: bool) -> None:
  text = _decode(doc, data, truncated)
  if text is None:
    return
  para: list[str] = []
  para_line = 0

  def flush() -> None:
    nonlocal para
    if para:
      doc.add(" ".join(para), "body", f"line {para_line}")
    para = []

  for i, line in enumerate(text.splitlines(), 1):
    m = re.match(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$", line)
    if m:
      flush()
      doc.add(m.group(2), "heading", f"line {i}")
    elif re.match(r"^\s*\|.*\|\s*$", line):
      flush()
      if not re.match(r"^\s*\|[\s:\-|]+\|\s*$", line):
        doc.add(" | ".join(c.strip() for c in line.strip().strip("|").split("|")), "cell", f"line {i}")
    elif re.match(r"^\s*(=+|-{2,})\s*$", line) and len(para) == 1:
      heading, para = para[0], []
      doc.add(heading, "heading", f"line {i - 1}")
    elif not line.strip():
      flush()
    else:
      if not para:
        para_line = i
      para.append(line.strip())
  flush()


def _plain_text(doc: Document, data: bytes, truncated: bool) -> None:
  text = _decode(doc, data, truncated)
  if text is None:
    return
  for block in re.split(r"\n\s*\n", text):
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    if not lines:
      continue
    start = text[: text.find(block)].count("\n") + 1 if block in text else 0
    heading = len(lines) == 1 and len(lines[0]) <= 80 and (
        lines[0].isupper() or lines[0].endswith(":") or bool(re.match(r"^\d+(\.\d+)*[.)]?\s+\S", lines[0]))
        or (not lines[0].endswith((".", ",", ";")) and len(lines[0].split()) <= 8 and lines[0][0].isupper()))
    doc.add(" ".join(lines), "heading" if heading else "body", f"line {start}")


class _HTMLText(HTMLParser):
  BLOCKS = {"p", "div", "li", "section", "article", "pre", "blockquote", "td", "th", "caption", "title"}

  def __init__(self, doc: Document):
    super().__init__()
    self.doc, self.buf, self.skip, self.heading = doc, [], 0, False
    self.row: list[str] | None = None
    self.n = 0

  def _flush(self, kind: str = "body") -> None:
    text = "".join(self.buf).strip()
    self.buf = []
    if not text:
      return
    self.n += 1
    if self.row is not None and kind == "cell":
      self.row.append(text)
    else:
      self.doc.add(text, "heading" if self.heading else kind, f"element {self.n}")

  def handle_starttag(self, tag, attrs):
    if tag in ("script", "style"):
      self.skip += 1
    elif tag == "tr":
      self._flush()
      self.row = []
    elif tag in self.BLOCKS or tag in ("br", "tr") or re.fullmatch(r"h[1-6]", tag):
      self._flush("cell" if self.row is not None else "body")
      self.heading = bool(re.fullmatch(r"h[1-6]|title", tag))

  def handle_endtag(self, tag):
    if tag in ("script", "style"):
      self.skip = max(self.skip - 1, 0)
    elif tag == "tr" and self.row is not None:
      self._flush("cell")
      self.n += 1
      self.doc.add(" | ".join(self.row), "cell", f"element {self.n}")
      self.row = None
    elif tag in self.BLOCKS or re.fullmatch(r"h[1-6]", tag):
      self._flush("cell" if self.row is not None else "body")
      self.heading = False

  def handle_data(self, data):
    if not self.skip:
      self.buf.append(data)


def _html(doc: Document, data: bytes, truncated: bool) -> None:
  text = _decode(doc, data, truncated)
  if text is None:
    return
  parser = _HTMLText(doc)
  parser.feed(text)
  parser.close()
  parser._flush()  # pylint: disable=protected-access


def _local(tag: str) -> str:
  return tag.rsplit("}", 1)[-1]


def _xml(doc: Document, data: bytes, only: frozenset[str] | None = None) -> None:
  if len(data) > MAX_PART_BYTES:
    doc.status = UNSUPPORTED
    doc.note("part_too_large", partial=False)
    return
  n = 0
  try:
    for _, el in ET.iterparse(io.BytesIO(data), events=("end",)):
      name = _local(el.tag)
      text = (el.text or "").strip()
      if text and (only is None or name in only):
        n += 1
        doc.add(text if only else f"{name}: {text}", "body", f"element {n}")
      el.clear()
  except ET.ParseError:
    doc.note("xml_parse_error")


def _json_value(v: Any) -> str:
  return json.dumps(v) if not isinstance(v, str) else v


def _json(doc: Document, data: bytes, truncated: bool) -> None:
  if truncated:
    doc.status = PARTIAL
    doc.note("partial_read")
    return
  text = _decode(doc, data, False)
  if text is None:
    return
  try:
    root = json.loads(text)
  except ValueError:
    doc.status = UNREADABLE
    doc.note("bad_json", partial=False)
    return
  n, stack = 0, [("", root, 0)]
  while stack:
    path, value, depth = stack.pop()
    if depth > 12:
      doc.note("depth_limit")
      continue
    if isinstance(value, dict):
      for k in reversed(list(value)):
        child = f"{path}.{k}" if path else str(k)
        n += 1
        doc.add(str(k).replace("_", " "), "key", f"json node {n}")
        stack.append((child, value[k], depth + 1))
    elif isinstance(value, list):
      for i in reversed(range(len(value))):
        stack.append((f"{path}[{i}]", value[i], depth + 1))
    else:
      n += 1
      label = path.rsplit(".", 1)[-1].replace("_", " ")
      doc.add(f"{label} {_json_value(value)[:200]}", "body", f"json node {n}")
    if n > MAX_UNITS * 2:
      doc.note("node_limit")
      break


def _ipynb(doc: Document, data: bytes, truncated: bool) -> None:
  if truncated:
    doc.status = PARTIAL
    doc.note("partial_read")
    return
  try:
    nb = json.loads(data.decode("utf-8-sig"))
    cells = nb["cells"]
  except (ValueError, KeyError, TypeError, UnicodeDecodeError):
    doc.status = UNREADABLE
    doc.note("bad_notebook", partial=False)
    return
  for i, cell in enumerate(cells, 1):
    src = cell.get("source", "")
    src = "".join(src) if isinstance(src, list) else str(src)
    if cell.get("cell_type") == "markdown":
      for line in src.splitlines():
        m = re.match(r"^\s*#{1,6}\s+(.*)$", line)
        doc.add(m.group(1) if m else line, "heading" if m else "body", f"cell {i}")
    else:
      doc.add(src[:MAX_UNIT_CHARS], "body", f"cell {i}")
      for out in cell.get("outputs", []) or []:
        txt = out.get("text") or (out.get("data") or {}).get("text/plain") or ""
        doc.add("".join(txt) if isinstance(txt, list) else str(txt), "body", f"cell {i} output")


def _open_zip(doc: Document, data: bytes, truncated: bool):
  zf, issues = formats._open_zip(data, truncated)  # pylint: disable=protected-access
  if zf is None:
    doc.status = PARTIAL if truncated or any(i.code == "too_large_to_check" for i in issues) else UNREADABLE
    doc.note(issues[0].code if issues else "bad_zip", partial=False)
  return zf


def _member(doc: Document, zf: zipfile.ZipFile, name: str):
  try:
    info = zf.getinfo(name)
  except KeyError:
    return None
  if info.file_size > MAX_PART_BYTES:
    doc.note("part_too_large")
    return None
  try:
    return ET.fromstring(zf.read(name))
  except ET.ParseError:
    doc.note("xml_parse_error")
    return None


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _docx(doc: Document, data: bytes, truncated: bool) -> None:
  zf = _open_zip(doc, data, truncated)
  if zf is None:
    return
  root = _member(doc, zf, "word/document.xml")
  body = root.find(W + "body") if root is not None else None
  if body is None:
    doc.status = doc.status if doc.status != INSPECTED else UNREADABLE
    return
  tables = paragraphs = 0
  for child in body:
    if child.tag == W + "p":
      paragraphs += 1
      text = "".join(
          (t.text or "") if t.tag == W + "t" else "\t" for t in child.iter() if t.tag in (W + "t", W + "tab"))
      style = child.find(f"{W}pPr/{W}pStyle")
      name = (style.get(W + "val") or "").lower() if style is not None else ""
      doc.add(text, "heading" if name.startswith(("heading", "title", "subtitle")) else "body", f"paragraph {paragraphs}")
    elif child.tag == W + "tbl":
      tables += 1
      for r, tr in enumerate(child.iter(W + "tr"), 1):
        cells = ["".join(t.text or "" for t in tc.iter(W + "t")).strip() for tc in tr.findall(W + "tc")]
        doc.add(" | ".join(c for c in cells if c), "cell", f"table {tables} row {r}")
  doc.note("headers_footers_not_read", partial=False)


def _pptx(doc: Document, data: bytes, truncated: bool) -> None:
  zf = _open_zip(doc, data, truncated)
  if zf is None:
    return
  slides = sorted(
      (int(m.group(1)), n) for n in zf.namelist() if (m := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", n)))
  for number, name in slides:
    root = _member(doc, zf, name)
    if root is None:
      continue
    loc = f"slide {number}"
    for sp in root.iter(P + "sp"):
      ph = sp.find(f".//{P}ph")
      title = ph is not None and ph.get("type") in ("title", "ctrTitle")
      for para in sp.iter(A + "p"):
        doc.add("".join(t.text or "" for t in para.iter(A + "t")), "heading" if title else "body", loc)
    for r, tr in enumerate(root.iter(A + "tr"), 1):
      cells = ["".join(t.text or "" for t in tc.iter(A + "t")).strip() for tc in tr.findall(A + "tc")]
      doc.add(" | ".join(c for c in cells if c), "cell", f"{loc} table row {r}")
  doc.note("notes_not_read", partial=False)


def _col_index(ref: str) -> int:
  n = 0
  for ch in re.match(r"[A-Z]+", ref).group():  # type: ignore[union-attr]
    n = n * 26 + ord(ch) - 64
  return n


def _xlsx(doc: Document, data: bytes, truncated: bool) -> None:
  zf = _open_zip(doc, data, truncated)
  if zf is None:
    return
  shared: list[str] = []
  sst = _member(doc, zf, "xl/sharedStrings.xml")
  if sst is not None:
    shared = ["".join(t.text or "" for t in si.iter(S + "t")) for si in sst.iter(S + "si")]
  wb = _member(doc, zf, "xl/workbook.xml")
  if wb is None:
    doc.status = doc.status if doc.status != INSPECTED else UNREADABLE
    return
  rels: dict[str, str] = {}
  rel_root = _member(doc, zf, "xl/_rels/workbook.xml.rels")
  if rel_root is not None:
    for rel in rel_root:
      target = rel.get("Target") or ""
      rels[rel.get("Id") or ""] = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
  formulas = 0
  for idx, sheet in enumerate(wb.iter(S + "sheet"), 1):
    doc.add(sheet.get("name") or "", "heading", f"sheet {idx}")
    path = rels.get(sheet.get(R + "id") or "") or f"xl/worksheets/sheet{idx}.xml"
    root = _member(doc, zf, path)
    if root is None:
      doc.note("sheet_not_read")
      continue
    first = True
    for row in root.iter(S + "row"):
      refs, values = [], []
      for c in row.iter(S + "c"):
        v = c.find(S + "v")
        kind = c.get("t")
        if c.find(S + "f") is not None:
          formulas += 1
        if kind == "inlineStr":
          val = "".join(t.text or "" for t in c.iter(S + "t"))
        elif v is None or v.text is None:
          continue
        elif kind == "s":
          try:
            val = shared[int(v.text)]
          except (ValueError, IndexError):
            val = ""
        elif kind == "b":
          val = "TRUE" if v.text == "1" else "FALSE"
        else:
          val = v.text
        if val.strip():
          refs.append(c.get("r") or "")
          values.append(val.strip())
      if values:
        doc.add(" | ".join(values), "heading" if first else "cell", f"sheet {idx} {refs[0]}:{refs[-1]}")
        first = False
  if formulas:
    doc.note("has_formulas", partial=False)


_PDF_STR = rb"\((?:\\.|[^\\()])*\)"
_PDF_SHOW = re.compile(
    rb"(?P<tj>(?:" + _PDF_STR + rb"|<[0-9A-Fa-f\s]*>)\s*(?:Tj|'|\"))"
    rb"|(?P<arr>\[(?:\\.|[^\]\\])*\]\s*TJ)|(?P<nl>T\*|Td|TD|ET)",
    re.S,
)
_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f", b"(": b"(", b")": b")", b"\\": b"\\"}


def _pdf_literal(raw: bytes) -> bytes:
  body, out, i = raw[1:-1], bytearray(), 0
  while i < len(body):
    ch = body[i : i + 1]
    if ch == b"\\" and i + 1 < len(body):
      nxt = body[i + 1 : i + 2]
      if nxt in _ESCAPES:
        out += _ESCAPES[nxt]
        i += 2
      elif nxt.isdigit():
        m = re.match(rb"[0-7]{1,3}", body[i + 1 :])
        out.append(int(m.group(), 8) & 0xFF) if m else None
        i += 1 + (len(m.group()) if m else 1)
      else:
        i += 2
    else:
      out += ch
      i += 1
  return bytes(out)


def _pdf_string(raw: bytes) -> tuple[str, bool]:
  """Decodes one PDF string operand; the flag is False if it is unreadable."""
  raw = raw.strip()
  if raw.startswith(b"<"):
    hexed = re.sub(rb"\s+", b"", raw[1:-1])
    if len(hexed) % 2:
      hexed += b"0"
    try:
      data = bytes.fromhex(hexed.decode("ascii"))
    except ValueError:
      return "", False
  else:
    data = _pdf_literal(raw)
  if data.startswith(b"\xfe\xff"):
    return data[2:].decode("utf-16-be", "replace"), True
  text = data.decode("latin-1")
  printable = sum(ch.isalnum() or ch in " .,;:-_()/%+=\u00b0" for ch in text)
  return text, bool(text) and (printable / len(text) >= 0.7) and "\x00" not in text


def _pdf_stream_text(stream: bytes) -> tuple[list[str], int, int]:
  """Returns `(lines, strings_decoded, strings_unreadable)` for a content stream."""
  lines, current, good, bad = [], [], 0, 0
  for m in _PDF_SHOW.finditer(stream):
    if m.group("nl"):
      if current:
        lines.append("".join(current))
        current = []
      continue
    if m.group("arr"):
      parts = re.findall(_PDF_STR + rb"|-?\d+(?:\.\d+)?", m.group("arr"))
      for part in parts:
        if part.startswith(b"("):
          text, ok = _pdf_string(part)
          good, bad = good + ok, bad + (not ok)
          current.append(text if ok else "")
        elif float(part) < -200:
          current.append(" ")
    else:
      operand = re.match(rb"(" + _PDF_STR + rb"|<[0-9A-Fa-f\s]*>)", m.group("tj"))
      text, ok = _pdf_string(operand.group(1)) if operand else ("", False)
      good, bad = good + ok, bad + (not ok)
      current.append(text if ok else "")
      current.append(" ")
  if current:
    lines.append("".join(current))
  return [re.sub(r"\s+", " ", ln).strip() for ln in lines if ln.strip()], good, bad


def _pdf_decode(dictionary: bytes, raw: bytes, budget: list[int]) -> bytes | None:
  filters = re.findall(rb"/(ASCII85Decode|ASCIIHexDecode|FlateDecode|Fl|A85|AHx|LZWDecode|DCTDecode|CCITTFaxDecode|JBIG2Decode|JPXDecode|RunLengthDecode)", dictionary)
  data = raw
  for f in filters:
    if f in (b"FlateDecode", b"Fl"):
      d = zlib.decompressobj()
      try:
        data = d.decompress(data, budget[0])
      except zlib.error:
        return None
      budget[0] -= len(data)
      if budget[0] <= 0:
        return None
    elif f in (b"ASCII85Decode", b"A85"):
      try:
        data = base64.a85decode(data.strip().removesuffix(b"~>"), adobe=False)
      except ValueError:
        return None
    elif f in (b"ASCIIHexDecode", b"AHx"):
      try:
        data = bytes.fromhex(re.sub(rb"\s|>", b"", data).decode("ascii"))
      except ValueError:
        return None
    else:
      return None
  return data


def _pdf(doc: Document, data: bytes, truncated: bool) -> None:
  if truncated:
    doc.status = PARTIAL
    doc.note("partial_read")
    return
  if b"/Encrypt" in data[-4096:] or b"/Encrypt" in data[:4096]:
    doc.status = UNSUPPORTED
    doc.note("pdf_encrypted", partial=False)
    return
  objects: dict[int, tuple[bytes, bytes | None]] = {}
  for m in re.finditer(rb"(\d+)\s+\d+\s+obj\b(.*?)\bendobj", data, re.S):
    body = m.group(2)
    s = re.search(rb"stream\r?\n(.*?)\r?\nendstream", body, re.S)
    objects[int(m.group(1))] = (body[: s.start()] if s else body, s.group(1) if s else None)
  # page order: the page tree if it can be followed, else the order of the objects
  pages: list[int] = []
  roots = [n for n, (d, _) in objects.items() if re.search(rb"/Type\s*/Pages\b", d) and b"/Parent" not in d]

  def walk(n: int, depth: int = 0) -> None:
    if depth > 20 or n not in objects:
      return
    d = objects[n][0]
    if re.search(rb"/Type\s*/Page\b(?!s)", d):
      pages.append(n)
    kids = re.search(rb"/Kids\s*\[(.*?)\]", d, re.S)
    for k in re.findall(rb"(\d+)\s+\d+\s+R", kids.group(1)) if kids else []:
      walk(int(k), depth + 1)

  for r in roots[:1]:
    walk(r)
  approximate = not pages
  if approximate:
    pages = [n for n, (d, _) in objects.items() if re.search(rb"/Type\s*/Page\b(?!s)", d)]
    if pages:
      doc.note("page_numbers_approximate", partial=False)
  stream_page: dict[int, int] = {}
  for number, n in enumerate(pages, 1):
    contents = re.search(rb"/Contents\s*(?:\[(.*?)\]|(\d+)\s+\d+\s+R)", objects[n][0], re.S)
    if contents:
      for ref in re.findall(rb"(\d+)\s+\d+\s+R", contents.group(1) or contents.group(2) + b" 0 R"):
        stream_page[int(ref)] = number
  budget, good, bad, streams, texty = [PDF_MAX_EXPANDED], 0, 0, 0, 0
  for n, (dictionary, raw) in objects.items():
    if raw is None or re.search(rb"/Subtype\s*/Image|/Type\s*/(?:ObjStm|XRef|Metadata)|/FontFile|/Length1", dictionary):
      if raw is not None and b"/ObjStm" in dictionary:
        doc.note("object_streams_not_read")
      continue
    streams += 1
    if streams > PDF_MAX_STREAMS:
      doc.note("stream_limit")
      break
    content = _pdf_decode(dictionary, raw, budget)
    if content is None:
      doc.note("stream_not_decoded")
      continue
    if not re.search(rb"\b(?:Tj|TJ)\b", content):
      continue
    texty += 1
    lines, g, b = _pdf_stream_text(content)
    good, bad = good + g, bad + b
    loc = f"page {stream_page[n]}" if n in stream_page else "page ?"
    chunk: list[str] = []
    for ln in lines:
      chunk.append(ln)
      if sum(map(len, chunk)) >= 200 or len(chunk) >= 4:
        doc.add(" ".join(chunk), "body", loc)
        chunk = []
    if chunk:
      doc.add(" ".join(chunk), "body", loc)
  total = good + bad
  doc.coverage = (good / total) if total else None
  if not doc.units:
    doc.status = UNSUPPORTED
    doc.note("pdf_no_extractable_text", partial=False)
  elif doc.coverage is not None and doc.coverage < 0.9:
    doc.note("pdf_fonts_unreadable")


def _png(doc: Document, data: bytes) -> None:
  doc.status = UNSUPPORTED
  doc.note("image_not_read_without_ocr", partial=False)
  if len(data) >= 24 and data[12:16] == b"IHDR":
    w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    doc.add(f"image {w}x{h} pixels", "meta", "file")


_IFC_ENTITY = re.compile(r"^#\d+\s*=\s*(IFC[A-Z0-9_]+)\s*\((.*)\)\s*;\s*$")


def _ifc(doc: Document, data: bytes, truncated: bool) -> None:
  text = _decode(doc, data, truncated)
  if text is None:
    return
  counts: dict[str, int] = {}
  names = 0
  for line in text.splitlines():
    m = _IFC_ENTITY.match(line.strip())
    if not m:
      continue
    counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    strings = re.findall(r"'((?:[^']|'')*)'", m.group(2))
    if len(strings) >= 2 and strings[1] and names < 2000:
      names += 1
      doc.add(f"{m.group(1).lower()} {strings[1]}", "entity", f"entity {m.group(1)}")
  for kind, n in sorted(counts.items()):
    doc.add(f"{kind.lower()} {n} instances", "entity", "entity types")
  doc.add(f"entity types {len(counts)} total instances {sum(counts.values())}", "meta", "file")


def _dxf(doc: Document, data: bytes, truncated: bool) -> None:
  if data.startswith(b"AutoCAD Binary DXF"):
    doc.status = UNSUPPORTED
    doc.note("binary_dxf", partial=False)
    return
  text = _decode(doc, data, truncated)
  if text is None:
    return
  lines = text.replace("\r", "").split("\n")
  entities: dict[str, int] = {}
  layers: set[str] = set()
  section, kind = "", ""
  for i in range(0, len(lines) - 1, 2):
    code, value = lines[i].strip(), lines[i + 1].strip()
    if code == "0":
      kind = value
      if value not in ("SECTION", "ENDSEC", "EOF") and section == "ENTITIES":
        entities[value] = entities.get(value, 0) + 1
    elif code == "2" and kind == "SECTION":
      section = value
    elif code == "2" and kind == "LAYER" and value:
      layers.add(value)
    elif code == "1" and kind in ("TEXT", "MTEXT", "ATTRIB"):
      doc.add(value, "body", f"entity {kind}")
    elif code == "8" and value:
      layers.add(value)
  for name in sorted(layers):
    doc.add(f"layer {name}", "entity", "layers")
  for kind_name, n in sorted(entities.items()):
    doc.add(f"{kind_name.lower()} {n} entities", "entity", "entity types")


def _zip_listing(doc: Document, data: bytes, truncated: bool) -> None:
  zf = _open_zip(doc, data, truncated)
  if zf is None:
    return
  for name in zf.namelist()[:500]:
    doc.add(name, "meta", "archive member")
  doc.status = UNSUPPORTED if doc.status == INSPECTED else doc.status
  doc.note("archive_contents_not_read", partial=False)


def extract_document(
    path: str, ext: str, data: bytes | None, truncated: bool = False, source: str = "instruction"
) -> Document:
  """Reads a deliverable's text units.

  Args:
    path: The deliverable's path (used as the document id).
    ext: Its extension, lower case, no dot.
    data: Its bytes as V1 read them, or `None` if V1 did not retain them.
    truncated: True if the read stopped at the protocol's 10 MB limit.
    source: "instruction" or "final_message".

  Returns:
    A `Document`. Never raises: a failure becomes status `unreadable`.
  """
  doc = Document(path, ext, source=source)
  if data is None:
    doc.status = NOT_RETAINED
    doc.note("bytes_not_retained", partial=False)
    return doc
  if truncated:
    doc.note("partial_read")
  try:
    if ext in ("csv", "tsv"):
      _csv(doc, data, truncated, "\t" if ext == "tsv" else ",")
    elif ext == "md":
      _markdown(doc, data, truncated)
    elif ext in ("txt", "py"):
      _plain_text(doc, data, truncated)
    elif ext == "html":
      _html(doc, data, truncated)
    elif ext == "xml":
      if truncated:
        doc.note("partial_read")
      _xml(doc, data)
    elif ext == "svg":
      _xml(doc, data, only=frozenset({"text", "tspan", "title", "desc"}))
    elif ext == "json":
      _json(doc, data, truncated)
    elif ext == "ipynb":
      _ipynb(doc, data, truncated)
    elif ext == "docx":
      _docx(doc, data, truncated)
    elif ext == "pptx":
      _pptx(doc, data, truncated)
    elif ext == "xlsx":
      _xlsx(doc, data, truncated)
    elif ext == "pdf":
      _pdf(doc, data, truncated)
    elif ext == "png":
      _png(doc, data)
    elif ext in ("jpg", "jpeg", "dwg"):
      doc.status = UNSUPPORTED
      doc.note("image_not_read_without_ocr" if ext != "dwg" else "dwg_not_readable", partial=False)
    elif ext == "ifc":
      _ifc(doc, data, truncated)
    elif ext == "dxf":
      _dxf(doc, data, truncated)
    elif ext == "zip":
      _zip_listing(doc, data, truncated)
    else:
      doc.status = UNSUPPORTED
      doc.note("no_extractor", partial=False)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    doc.status = UNREADABLE
    doc.note(f"extractor_error:{type(exc).__name__}", partial=False)
  if doc.status == INSPECTED and truncated:
    doc.status = PARTIAL
  return doc.finish()


# --- Collecting evidence for a requirement ------------------------------------


@dataclasses.dataclass
class Evidence:
  """One link between a requirement and a place in a deliverable."""

  requirement_id: str
  path: str
  locator: str  # content-free: "page 3", "sheet 1 B5:C5", "line 12"
  strength: str  # a key of STRENGTH_RANK
  status: str  # collection status of the document: inspected/partial/...
  excerpt: str = ""  # short supporting text; kept out of the default log
  section: str = ""  # nearest heading; kept out of the default log
  kind: str = ""  # the unit kind: heading, body, cell, ...
  terms_matched: int = 0
  terms_total: int = 0
  source: str = "instruction"

  def to_dict(self, detail: bool = True) -> dict[str, Any]:
    d = dataclasses.asdict(self)
    if not detail:
      d.pop("excerpt")
      d.pop("section")
    return d


@dataclasses.dataclass
class EvidenceSet:
  """What `collect_evidence` found for one requirement."""

  requirement_id: str
  evidence: list[Evidence] = dataclasses.field(default_factory=list)
  documents: int = 0  # how many documents were searched
  statuses: dict[str, int] = dataclasses.field(default_factory=dict)  # by document status
  terms_total: int = 0
  terms_found: int = 0  # distinct terms found anywhere in the searched documents
  best: str = ""  # the best strength found, "" if nothing

  @property
  def searchable(self) -> int:
    return self.statuses.get(INSPECTED, 0) + self.statuses.get(PARTIAL, 0)

  @property
  def fully_inspected(self) -> bool:
    return self.documents > 0 and self.statuses.get(INSPECTED, 0) == self.documents


_NA_PHRASE = re.compile(
    r"\b(?:not applicable|n/a|does not apply|do not apply|not required|not relevant|not needed|omitted"
    r"|none required|no [a-z ]{0,30} required)\b", re.I)
_NUMBER = re.compile(r"(?<![\w.])[-+]?\d+(?:[.,]\d+)?")


def _seq(term: str) -> list[str]:
  return _tokens(term)


def _find(seq: list[str], toks: list[str]) -> bool:
  n = len(seq)
  if n == 0:
    return False
  if n == 1:
    return seq[0] in toks
  return any(toks[i : i + n] == seq for i in range(len(toks) - n + 1))


def _excerpt(text: str) -> str:
  text = re.sub(r"\s+", " ", text).strip()
  return text if len(text) <= MAX_EXCERPT_CHARS else text[: MAX_EXCERPT_CHARS - 1] + "\u2026"


def _unit_has_unit(text: str, units: list[str]) -> bool:
  return any(re.search(r"(?<![A-Za-z])" + re.escape(u) + r"(?![A-Za-z])", text) for u in units)


def _numbers_beyond_terms(text: str, matched: list[str]) -> bool:
  for term in matched:
    text = re.sub(re.escape(term), " ", text, flags=re.I)
  return bool(_NUMBER.search(text))


def collect_evidence(
    req: rq.Requirement, documents: list[Document], max_items: int = MAX_EVIDENCE_PER_REQUIREMENT
) -> EvidenceSet:
  """Finds where the deliverables carry a (non-deliverable) requirement's terms.

  A `deliverable` requirement has no text evidence: see `file_evidence`.
  Documents named by `req.applies_to` are searched, or all documents if it is
  empty. Only documents with a searchable status (`inspected`/`partial`) can
  yield evidence; the others are counted in `statuses`.
  """
  chosen = [d for d in documents if not req.applies_to or d.path in req.applies_to]
  out = EvidenceSet(req.id, documents=len(chosen))
  for d in chosen:
    out.statuses[d.status] = out.statuses.get(d.status, 0) + 1
  terms = list(req.phrases) + list(req.terms)
  out.terms_total = len(terms)
  if not terms:
    return out
  seqs = [_seq(t) for t in terms]
  need_all = req.term_mode == "all"
  found: set[int] = set()
  scored: list[tuple[int, int, Evidence]] = []
  for d in chosen:
    if d.status not in (INSPECTED, PARTIAL):
      continue
    toks, inverted = d.index()
    candidates: set[int] = set()
    for seq in seqs:
      if seq:
        candidates.update(inverted.get(seq[0], ()))
    for i in sorted(candidates):
      matched = [k for k, seq in enumerate(seqs) if _find(seq, toks[i])]
      if not matched:
        continue
      found.update(matched)
      unit = d.units[i]
      full = len(matched) == len(seqs) if need_all else bool(matched)
      matched_text = [terms[k] for k in matched]
      if req.expected_evidence == "reference" and full:
        strength = "reference"
      elif unit.kind == "heading" and (full or (len(seqs) > 2 and len(matched) >= math.ceil(0.6 * len(seqs)))):
        strength = "heading"
      elif full and req.expected_evidence == "numeric_value":
        if _numbers_beyond_terms(unit.text, matched_text):
          strength = "numeric" if not req.units or _unit_has_unit(unit.text, req.units) else "numeric_no_unit"
        else:
          strength = "colocated"
      elif full:
        strength = "colocated"
      else:
        strength = "mention"
      scored.append((STRENGTH_RANK[strength], len(matched), Evidence(
          req.id, d.path, unit.locator, strength, d.status, _excerpt(unit.text), unit.section, unit.kind,
          len(matched), len(seqs), d.source)))
  scored.sort(key=lambda t: (-t[0], -t[1]))
  out.evidence = [e for _, _, e in scored[:max_items]]
  out.terms_found = len(found)
  out.best = out.evidence[0].strength if out.evidence else ""
  if req.condition and req.condition.terms:
    cseqs = [_seq(t) for t in req.condition.terms]
    for d in chosen:
      if d.status not in (INSPECTED, PARTIAL):
        continue
      toks, _ = d.index()
      for i, u in enumerate(d.units):
        if _NA_PHRASE.search(u.text) and any(_find(s, toks[i]) for s in cseqs):
          out.evidence.append(Evidence(
              req.id, d.path, u.locator, "explicit_na", d.status, _excerpt(u.text), u.section, u.kind,
              source=d.source))
          break
  return out


def file_evidence(req: rq.Requirement, check: Any) -> Evidence | None:
  """Evidence for a `deliverable` requirement: V1's fact about the file.

  Args:
    req: A requirement with a `deliverable_path`.
    check: The V1 `FileCheck` for that path, or `None`.
  """
  if check is None:
    return None
  observation = f"file {'exists' if check.exists else 'absent'}; structural state {check.state}"
  if check.size is not None:
    observation += f"; {check.size} bytes"
  return Evidence(
      req.id, req.deliverable_path or check.path, "file", "structural", "inspected", observation,
      kind="file", source=check.source)
