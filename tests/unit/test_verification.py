"""Unit tests for structural deliverable verification (stdlib unittest)."""

import asyncio
import io
import json
import os
import re
import stat
import tempfile
import time
import tracemalloc
import unittest
import zipfile

from ple.verification.v1 import formats
from ple.verification.v1 import verifier as v
from tests.fixtures import fakes


def codes(check):
  return {i.code for i in check.issues}


def refs(text, wd="/app"):
  return v.extract_refs(text, wd)


class ExtractPathsTest(unittest.TestCase):

  def test_absolute_and_relative(self):
    text = "Write /app/out/report.pdf and also data.csv, then `notes.md`."
    self.assertEqual(
        v.extract_paths(text, "/app"),
        ["/app/out/report.pdf", "/app/data.csv", "/app/notes.md"],
    )

  def test_ignores_placeholders_globs_urls_and_dirs(self):
    text = (
        "<name>.pdf {id}.json *.csv https://x.org/a.pdf /app/out/ ~/x.md"
        " e.g. i.e. v1.2 .pdf"
    )
    self.assertEqual(v.extract_paths(text, "/app"), [])

  def test_dedupes_and_normalises(self):
    self.assertEqual(
        v.extract_paths("/app/b.csv ./b.csv /app/./b.csv", "/app"), ["/app/b.csv"]
    )

  def test_dotdot_paths_are_left_for_the_container_to_resolve(self):
    self.assertEqual(
        v.extract_paths("/app/a/../b.csv /app/b.csv", "/app"),
        ["/app/a/../b.csv", "/app/b.csv"],
    )

  def test_trailing_punctuation_and_markdown(self):
    self.assertEqual(
        v.extract_paths("Save **/app/x.xlsx**. (see /app/y.json)", "/app"),
        ["/app/x.xlsx", "/app/y.json"],
    )

  # --- F4 regressions -------------------------------------------------------
  def test_paths_with_spaces_when_quoted(self):
    for text in (
        'Write "/app/out/My Report.pdf" now',
        "Write `/app/out/My Report.pdf` now",
        "Write “/app/out/My Report.pdf” now",
        "Write «/app/out/My Report.pdf» now",
    ):
      self.assertEqual(v.extract_paths(text, "/app"), ["/app/out/My Report.pdf"], text)
    self.assertTrue(refs('"/app/out/My Report.pdf"')[0].strong)

  def test_unquoted_spaces_do_not_invent_a_strong_path(self):
    # split at the space: the tail is a bare name, so it can only warn
    got = refs("Write /app/out/My Report.pdf now")
    self.assertEqual([(r.path, r.strong) for r in got], [("/app/Report.pdf", False)])

  def test_unicode_quotes_punctuation_and_dashes(self):
    cases = {
        "Save to “/app/out/report.pdf” please": "/app/out/report.pdf",
        "Save to ‘/app/out/r.csv’ please": "/app/out/r.csv",
        "Output:/app/out/report.pdf": "/app/out/report.pdf",
        "Write /app/out/report.pdf—then stop": "/app/out/report.pdf",
        "Write /app/out/report.pdf–then stop": "/app/out/report.pdf",
        "Result → /app/out/report.pdf": "/app/out/report.pdf",
        "Files: [/app/a.csv], (/app/b.csv)": "/app/a.csv",
    }
    for text, first in cases.items():
      self.assertEqual(v.extract_paths(text, "/app")[0], first, text)

  def test_urls_are_not_split_into_paths(self):
    self.assertEqual(v.extract_paths("see https://x.org/a/b.pdf and file:///x/y.csv", "/app"), [])

  def test_negated_paths_are_excluded(self):
    cases = {
        "Do NOT create notes.md; write memo.pdf": ["/app/memo.pdf"],
        "Do not modify /app/data/input.csv. Write /app/out/result.csv": ["/app/out/result.csv"],
        "Write /app/y.csv instead of /app/x.csv": ["/app/y.csv"],
        "Never write to /app/tmp/x.csv": [],
        "Please avoid creating /app/scratch.txt": [],
        "Do not write /app/a.csv or /app/b.csv": [],
        "Don't forget to write /app/out/r.pdf": ["/app/out/r.pdf"],
        "Make sure not to omit /app/out/r.pdf": ["/app/out/r.pdf"],
    }
    for text, want in cases.items():
      self.assertEqual(v.extract_paths(text, "/app"), want, text)

  def test_example_filenames_are_excluded(self):
    cases = [
        "e.g. summary.md might help",
        "a name such as report_v2.pdf",
        "for example `x.csv`",
        "something like out.csv",
    ]
    for text in cases:
      self.assertEqual(v.extract_paths(text, "/app"), [], text)

  def test_alternatives_share_a_group(self):
    got = refs("Produce /app/report.pdf or /app/report.docx")
    self.assertEqual(len(got), 2)
    self.assertIsNotNone(got[0].group)
    self.assertEqual(got[0].group, got[1].group)
    self.assertIsNone(refs("Write /app/a.pdf and /app/b.pdf")[0].group)

  def test_strong_and_weak(self):
    strength = {r.path: r.strong for r in refs("/app/x.csv out/y.csv z.csv `w.csv` 'v.csv'")}
    self.assertEqual(
        strength,
        {"/app/x.csv": True, "/app/out/y.csv": True, "/app/z.csv": False,
         "/app/w.csv": True, "/app/v.csv": True},
    )

  def test_prose_filename_is_weak(self):
    got = refs("See Fig.png for details")
    self.assertEqual([(r.path, r.strong) for r in got], [("/app/Fig.png", False)])

  def test_limit_is_about_one_hundred(self):
    many = " ".join(f"/app/in/f{i}.csv" for i in range(150))
    self.assertEqual(len(v.extract_paths(many, "/app")), v.MAX_PATHS)
    self.assertGreaterEqual(v.MAX_PATHS, 100)
    inputs = " ".join(f"/app/in/in{i}.csv" for i in range(35))
    self.assertIn("/app/out/final.pdf", v.extract_paths(inputs + " then write /app/out/final.pdf", "/app"))


class FormatTest(unittest.TestCase):

  def errs(self, ext, data, truncated=False):
    return {i.code for i in formats.validate(ext, data, truncated) if i.severity == "error"}

  def all_codes(self, ext, data, truncated=False):
    return {i.code for i in formats.validate(ext, data, truncated)}

  def test_valid_files_have_no_errors_or_warnings(self):
    ifc = (b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n#1=IFCPROJECT('x');\n"
           b"ENDSEC;\nEND-ISO-10303-21;\n")
    good = {
        "pdf": fakes.make_pdf(), "csv": b"a,b\n1,2\n3,4\n", "xlsx": fakes.make_xlsx(),
        "docx": fakes.make_docx(), "png": fakes.make_png(), "json": b'{"a": 1}',
        "md": b"# Title\n", "py": b"x = 1\n", "ifc": ifc,
    }
    for ext, data in good.items():
      self.assertEqual(formats.validate(ext, data), [], ext)

  def test_invalid_files(self):
    self.assertIn("bad_signature", self.errs("pdf", b"not a pdf at all"))
    self.assertIn("truncated_file", self.errs("pdf", fakes.make_pdf()[:-30]))
    self.assertIn("bad_zip", self.errs("xlsx", b"plain text"))
    self.assertIn("bad_zip", self.errs("xlsx", fakes.make_xlsx()[:-40]))
    self.assertIn("empty_content", self.errs("xlsx", fakes.make_xlsx(False)))
    self.assertIn("missing_part", self.errs("docx", fakes.make_zip({"a": "b"})))
    self.assertIn("bad_json", self.errs("json", b"{oops"))
    self.assertIn("binary_content", self.errs("csv", b"a,b\x00\x01\n"))
    self.assertIn("empty_content", self.errs("csv", b"\n\n  \n"))
    self.assertIn("empty_content", self.errs("txt", b"   \n"))
    self.assertIn("syntax_error", self.errs("py", b"def (:\n"))
    self.assertIn("bad_signature", self.errs("png", b"GIF89a"))
    self.assertIn("bad_signature", self.errs("ifc", b"hello"))

  def test_csv_warnings(self):
    self.assertIn("ragged_rows", self.all_codes("csv", b"a,b\n1,2,3\n4\n"))
    self.assertIn("header_only", self.all_codes("csv", b"only,header\n"))
    self.assertIn("not_utf8", self.all_codes("csv", "a\nb\xe9\n".encode("latin-1")))

  # --- F3 regressions -------------------------------------------------------
  def test_json_non_finite_numbers_warn(self):
    self.assertIn("non_finite_number", self.all_codes("json", b'{"s": NaN}'))
    self.assertIn("non_finite_number", self.all_codes("json", b"[Infinity, -Infinity]"))
    self.assertNotIn("non_finite_number", self.all_codes("json", b'{"s": "NaN"}'))

  def test_docx_text_matching_is_accurate(self):
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'

    def docx(body):
      return fakes.make_zip({"[Content_Types].xml": "<Types/>",
                             "word/document.xml": f"<w:document {ns}><w:body>{body}</w:body></w:document>"})
    self.assertIn("no_text", self.all_codes("docx", docx("<w:tbl/>")))
    self.assertIn("no_text", self.all_codes("docx", docx("<w:p><w:r><w:tab/></w:r></w:p>")))
    self.assertIn("no_text", self.all_codes("docx", docx("<w:p><w:r><w:t>  </w:t></w:r></w:p>")))
    self.assertNotIn("no_text", self.all_codes("docx", docx("<w:p><w:r><w:t>Hi</w:t></w:r></w:p>")))

  def test_xlsx_counts_cells_not_rows(self):
    main = fakes.MAIN

    def xlsx(sheet_data):
      return fakes.make_zip({
          "[Content_Types].xml": "<Types/>",
          "xl/workbook.xml": f'<workbook xmlns="{main}"><sheets><sheet name="S" sheetId="1"/></sheets></workbook>',
          "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{main}"><sheetData>{sheet_data}</sheetData></worksheet>',
      })
    self.assertIn("empty_content", self.errs("xlsx", xlsx('<row r="1"/>')))
    self.assertIn("empty_content", self.errs("xlsx", xlsx('<row r="1"><c r="A1" s="1"/></row>')))
    self.assertIn("empty_content", self.errs("xlsx", xlsx("")))
    self.assertEqual(self.errs("xlsx", xlsx('<row r="1"><c r="A1"><v>1</v></c></row>')), set())
    self.assertEqual(self.errs("xlsx", xlsx('<row r="1"><c r="A1" t="s"><v>0</v></c></row>')), set())

  def test_png_requires_a_valid_ihdr(self):
    self.assertIn("bad_header", self.errs("png", b"\x89PNG\r\n\x1a\nIEND"))
    self.assertIn("bad_header", self.errs("png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"IEND"))
    bad_crc = bytearray(fakes.make_png())
    bad_crc[30] ^= 0xFF
    self.assertIn("bad_header", self.errs("png", bytes(bad_crc)))
    self.assertEqual(self.errs("png", fakes.make_png()), set())

  def test_pdf_eof_window_is_wider(self):
    self.assertEqual(self.errs("pdf", fakes.make_pdf() + b"\n" * 5000), set())
    self.assertIn("truncated_file", self.errs("pdf", fakes.make_pdf() + b"\n" * 20000))

  def test_ifc_without_entities_warns(self):
    empty = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
    self.assertIn("no_entities", self.all_codes("ifc", empty))
    self.assertEqual(self.errs("ifc", empty), set())

  def test_nul_anywhere_in_a_text_file_is_binary(self):
    self.assertIn("binary_content", self.errs("txt", b"hello " * 5000 + b"\x00"))
    self.assertIn("binary_content", self.errs("csv", b"a,b\n" * 5000 + b"\x00"))

  # --- partial reads ---------------------------------------------------------
  def test_every_validator_flags_a_partial_read(self):
    samples = {
        "pdf": fakes.make_pdf(), "xlsx": fakes.make_xlsx(), "docx": fakes.make_docx(),
        "pptx": fakes.make_zip({"x": "y"}), "zip": fakes.make_zip({"x": "y"}),
        "csv": b"a,b\n1,2\n", "tsv": b"a\tb\n", "json": b'{"a": 1}', "ipynb": b"{}",
        "md": b"hi", "txt": b"hi", "html": b"<p>x</p>", "xml": b"<a/>", "py": b"x=1\n",
        "png": fakes.make_png(), "jpg": b"\xff\xd8\xff\xd9", "jpeg": b"\xff\xd8\xff\xd9",
        "svg": b"<svg/>", "dxf": b"0\nSECTION\n", "dwg": b"AC1027xxxx",
        "ifc": b"ISO-10303-21;\nHEADER;\nDATA;\n#1=X();\n",
    }
    self.assertEqual(set(samples), set(formats.VALIDATORS))
    for ext, data in samples.items():
      got = formats.validate(ext, data, truncated=True)
      self.assertTrue(
          any(i.code == "partial_read" for i in got) or any(i.severity == "error" for i in got),
          (ext, got),
      )

  # --- F6/F7 -----------------------------------------------------------------
  def test_messages_never_quote_content(self):
    secret = b"TOP-SECRET-VALUE"
    for ext in ("json", "csv", "py", "xml", "ifc", "pdf"):
      for i in formats.validate(ext, b"{" + secret + b"\x00"):
        self.assertNotIn("TOP-SECRET", i.message)

  def test_corrupt_zip_message_does_not_echo_the_member_name(self):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
      zf.writestr("SECRET-NAME.bin", b"hello world" * 10)
    raw = bytearray(buf.getvalue())
    raw[raw.index(b"hello world")] ^= 0xFF
    issues = formats.validate("zip", bytes(raw))
    self.assertEqual([i.code for i in issues], ["corrupt_zip"])
    self.assertNotIn("SECRET", issues[0].message)

  def test_size_limits_leave_big_files_unchecked(self):
    big = b"x = 1\n" * (formats.SIZE_LIMITS["py"] // 6 + 10)
    self.assertEqual([i.code for i in formats.validate("py", big)], ["too_large_to_check"])
    xml = b"<a>" + b"<b/>" * (formats.SIZE_LIMITS["xml"] // 4 + 10) + b"</a>"
    self.assertEqual([i.code for i in formats.validate("xml", xml)], ["too_large_to_check"])

  def test_zip_expansion_limit(self):
    old = formats.MAX_UNCOMPRESSED_BYTES
    formats.MAX_UNCOMPRESSED_BYTES = 1000
    self.addCleanup(setattr, formats, "MAX_UNCOMPRESSED_BYTES", old)
    data = fakes.make_zip({"[Content_Types].xml": "<Types/>", "big": "0" * 5000})
    self.assertEqual([i.code for i in formats.validate("zip", data)], ["too_large_to_check"])

  def test_csv_is_streamed_not_materialised(self):
    data = (b"1,2,3,4,5\n" * 600_000)[:5_000_000]
    tracemalloc.start()
    try:
      issues = formats.validate("csv", data)
      _, peak = tracemalloc.get_traced_memory()
    finally:
      tracemalloc.stop()
    self.assertEqual(issues, [])
    self.assertLess(peak, 30 << 20, f"peak {peak >> 20} MB: rows were kept in memory")


class AsyncCase(unittest.IsolatedAsyncioTestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.wd = os.path.realpath(self.tmp.name)
    self.addCleanup(self.tmp.cleanup)

  def outside_dir(self):
    other = tempfile.TemporaryDirectory()
    self.addCleanup(other.cleanup)
    return os.path.realpath(other.name)

  def session(self, instruction, **kw):
    return fakes.FakeSession(self.wd, instruction, **kw)

  async def flow(self, instruction, files=None, pre=None, final="done", snapshot=True, **kw):
    """The real order of events: inputs exist, snapshot, the agent writes, verify."""
    for name, data in (pre or {}).items():
      fakes.put(self.wd, name, data)
    session = self.session(instruction, **kw)
    verifier = v.DeliverableVerifier(session)
    if snapshot:
      await verifier.snapshot()
    for name, data in (files or {}).items():
      fakes.put(self.wd, name, data)
    return session, verifier, await verifier.verify(final)

  def only(self, result, name=None):
    checks = [c for c in result.checks if name is None or os.path.basename(c.path) == name]
    self.assertEqual(len(checks), 1, [c.path for c in result.checks])
    return checks[0]


class VerifierTest(AsyncCase):

  async def test_valid_deliverables_pass(self):
    ins = f"Write {self.wd}/report.pdf, {self.wd}/data.csv and {self.wd}/m.xlsx"
    _, _, result = await self.flow(ins, {
        "report.pdf": fakes.make_pdf(), "data.csv": "a,b\n1,2\n", "m.xlsx": fakes.make_xlsx()})
    self.assertEqual(result.status, v.PASSED)
    self.assertTrue(result.verified)
    self.assertEqual([c.state for c in result.checks], ["ok"] * 3)

  async def test_missing_deliverable_fails(self):
    _, _, result = await self.flow(f"Save {self.wd}/report.pdf")
    self.assertEqual(result.status, v.FAILED)
    self.assertFalse(result.verified)
    self.assertIn("missing_deliverable", codes(result.checks[0]))

  async def test_empty_file_fails(self):
    _, _, result = await self.flow(f"Save {self.wd}/out.csv", {"out.csv": b""})
    self.assertEqual(result.status, v.FAILED)
    self.assertIn("empty_file", codes(result.checks[0]))

  async def test_invalid_format_fails(self):
    _, _, result = await self.flow(f"Save {self.wd}/r.pdf", {"r.pdf": b"this is text, not a PDF"})
    self.assertEqual(result.status, v.FAILED)
    self.assertIn("bad_signature", codes(result.checks[0]))

  async def test_multiple_deliverables_report_each(self):
    ins = f"{self.wd}/good.csv {self.wd}/bad.json {self.wd}/gone.pdf"
    _, _, result = await self.flow(ins, {"good.csv": "a\n1\n", "bad.json": "{"})
    states = {os.path.basename(c.path): c.state for c in result.checks}
    self.assertEqual(states, {"good.csv": "ok", "bad.json": "failed", "gone.pdf": "failed"})
    self.assertEqual(result.status, v.FAILED)

  async def test_unreadable_file_fails(self):
    path = f"{self.wd}/r.csv"
    session = self.session(f"Save {path}")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    fakes.put(self.wd, "r.csv", "a\n1\n")
    session.read_overrides[path] = {"ok": False, "error": "permission denied"}
    result = await verifier.verify("done")
    self.assertEqual(result.status, v.FAILED)
    self.assertIn("unreadable", codes(result.checks[0]))

  async def test_malformed_xlsx_and_truncated_pdf(self):
    ins = f"{self.wd}/m.xlsx {self.wd}/r.pdf"
    _, _, result = await self.flow(ins, {
        "m.xlsx": fakes.make_xlsx()[:-25], "r.pdf": fakes.make_pdf()[:-25]})
    self.assertEqual([c.state for c in result.checks], ["failed", "failed"])

  # --- F1: partial reads -----------------------------------------------------
  async def test_partial_read_is_partial_never_verified(self):
    for name, garbage in (("a.xlsx", b"PK\x03\x04" + b"junk" * 10),
                          ("a.pdf", b"%PDF-1.4 whatever"),
                          ("a.docx", b"not a zip at all"),
                          ("a.ifc", b"ISO-10303-21;\nHEADER;\nDATA;\n#1=X();\n")):
      path = f"{self.wd}/{name}"
      session = self.session(f"Save {path}")
      verifier = v.DeliverableVerifier(session)
      await verifier.snapshot()
      fakes.put(self.wd, name, garbage)
      reply = fakes.read_local(path)
      reply["truncated"] = True
      session.read_overrides[path] = reply
      result = await verifier.verify("done")
      self.assertEqual(result.status, v.PARTIAL, name)
      self.assertIs(result.verified, False, name)
      self.assertEqual(result.checks[0].state, "unchecked", name)
      self.assertIn("partial_read", codes(result.checks[0]), name)

  async def test_partial_read_with_a_visible_error_still_fails(self):
    path = f"{self.wd}/a.pdf"
    session = self.session(f"Save {path}")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    fakes.put(self.wd, "a.pdf", b"this is text")
    reply = fakes.read_local(path)
    reply["truncated"] = True
    session.read_overrides[path] = reply
    self.assertEqual((await verifier.verify("done")).status, v.FAILED)

  # --- F2: warning semantics -------------------------------------------------
  async def test_warning_only_outcomes_are_not_verified(self):
    cases = {
        "a.json": b"{}", "b.csv": b"only,header\n", "c.pdf": b"%PDF-1.4\n%%EOF\n",
        "d.json": b'{"x": NaN}',
        "e.docx": fakes.make_zip({"[Content_Types].xml": "<T/>", "word/document.xml": "<d/>"}),
    }
    for name, data in cases.items():
      _, _, result = await self.flow(f"Save {self.wd}/{name}", {name: data})
      self.assertEqual(result.status, v.PASSED_WITH_WARNINGS, name)
      self.assertIs(result.verified, False, name)
      check = result.checks[0]
      self.assertEqual(check.state, "warning", name)
      self.assertTrue(any(i.severity == "warning" for i in check.issues), name)  # diagnostics kept
      os.unlink(f"{self.wd}/{name}")

  async def test_only_a_clean_pass_is_verified(self):
    _, _, result = await self.flow(f"Save {self.wd}/a.csv", {"a.csv": "a,b\n1,2\n"})
    self.assertEqual((result.status, result.verified), (v.PASSED, True))
    for status in (v.PASSED_WITH_WARNINGS, v.FAILED, v.PARTIAL, v.NO_DELIVERABLES,
                   v.SKIPPED, v.TIMED_OUT, v.CANCELLED, v.ERRORED):
      self.assertFalse(v.VerificationResult(status=status).verified, status)

  async def test_one_warning_among_clean_files_blocks_verified(self):
    ins = f"{self.wd}/a.csv {self.wd}/b.json"
    _, _, result = await self.flow(ins, {"a.csv": "a\n1\n", "b.json": "{}"})
    self.assertEqual(result.status, v.PASSED_WITH_WARNINGS)

  # --- F4: strong and weak ---------------------------------------------------
  async def test_weak_missing_path_only_warns(self):
    _, _, result = await self.flow("Write results.csv")
    self.assertEqual(result.status, v.PASSED_WITH_WARNINGS)
    self.assertFalse(result.verified)
    self.assertIn("possible_deliverable_missing", codes(result.checks[0]))

  async def test_weak_malformed_path_only_warns(self):
    _, _, result = await self.flow("Write results.json", {"results.json": "{"})
    self.assertEqual(result.status, v.PASSED_WITH_WARNINGS)
    self.assertIn("bad_json", codes(result.checks[0]))

  async def test_strong_bare_name_in_backticks_can_fail(self):
    _, _, result = await self.flow("Write `results.csv`")
    self.assertEqual(result.status, v.FAILED)

  async def test_negated_and_example_paths_are_not_deliverables(self):
    ins = f"Do not create {self.wd}/notes.md. Write {self.wd}/memo.csv (e.g. {self.wd}/ex.csv)."
    _, _, result = await self.flow(ins, {"memo.csv": "a\n1\n"})
    self.assertEqual([os.path.basename(c.path) for c in result.checks], ["memo.csv"])
    self.assertEqual(result.status, v.PASSED)

  async def test_alternative_deliverables(self):
    ins = f"Produce {self.wd}/report.pdf or {self.wd}/report.docx"
    _, _, result = await self.flow(ins, {"report.docx": fakes.make_docx()})
    self.assertEqual(result.status, v.PASSED)
    self.assertEqual(self.only(result, "report.pdf").state, "skipped")
    _, _, none = await self.flow(f"Produce {self.wd}/a.pdf or {self.wd}/a.docx")
    self.assertEqual(none.status, v.FAILED)

  async def test_quoted_path_with_spaces_is_verified(self):
    ins = f'Write "{self.wd}/out/My Report.pdf"'
    _, _, result = await self.flow(ins, {"out/My Report.pdf": fakes.make_pdf()})
    self.assertEqual(result.status, v.PASSED)

  async def test_unicode_quoted_path_is_verified(self):
    ins = f"Save to “{self.wd}/r.csv”—thanks"
    _, _, result = await self.flow(ins, {"r.csv": "a\n1\n"})
    self.assertEqual(result.status, v.PASSED)

  # --- F5: snapshot ------------------------------------------------------------
  async def test_unchanged_input_is_not_a_deliverable_and_is_counted(self):
    ins = f"Read {self.wd}/data/in.csv and write {self.wd}/out.csv"
    _, _, result = await self.flow(ins, {"out.csv": "y\n2\n"}, pre={"data/in.csv": "x\n1\n"})
    self.assertEqual(self.only(result, "in.csv").state, "skipped")
    self.assertEqual(result.status, v.PASSED)
    self.assertEqual(result.unchanged_inputs, 1)
    self.assertEqual(result.named_paths, 2)
    self.assertIn("unchanged=1", result.summary())
    self.assertEqual(result.to_dict()["unchanged_inputs"], 1)

  async def test_unchanged_malformed_input_never_fails_the_task(self):
    _, _, result = await self.flow(f"Input {self.wd}/in.json", pre={"in.json": "{ not json"})
    self.assertEqual(result.status, v.NO_DELIVERABLES)

  async def test_same_size_rewrite_with_restored_mtime_is_detected(self):
    path = os.path.join(self.wd, "t.csv")
    fakes.put(self.wd, "t.csv", "a,b\n1,2\n")
    before = os.stat(path)
    session = self.session(f"Fill in {path}")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    await asyncio.sleep(1.1)  # stat times are whole seconds; Pi runs far longer
    fakes.put(self.wd, "t.csv", "X,Y\n9,9\n")  # same size
    os.utime(path, (before.st_atime, before.st_mtime))  # mtime restored, like cp -p
    result = await verifier.verify("done")
    self.assertEqual(result.unchanged_inputs, 0)
    self.assertEqual(result.checks[0].state, "ok")

  async def test_replaced_file_with_new_inode_is_detected(self):
    path = os.path.join(self.wd, "t.csv")
    fakes.put(self.wd, "t.csv", "a,b\n1,2\n")
    before = os.stat(path)
    session = self.session(f"Fill in {path}")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    os.unlink(path)
    fakes.put(self.wd, "t.csv", "X,Y\n9,9\n")
    os.utime(path, (before.st_atime, before.st_mtime))
    self.assertEqual((await verifier.verify("done")).unchanged_inputs, 0)

  async def test_modified_input_is_checked(self):
    path = os.path.join(self.wd, "t.csv")
    fakes.put(self.wd, "t.csv", "a\n1\n")
    session = self.session(f"Fill in {path}")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    fakes.put(self.wd, "t.csv", "")
    self.assertEqual((await verifier.verify("done")).status, v.FAILED)

  async def test_snapshot_failure_is_conservative(self):
    fakes.put(self.wd, "in.json", "{ intentionally broken sample input")
    session = self.session(f"Input is {self.wd}/in.json; write {self.wd}/gone.csv")
    session.exec_error = RuntimeError("boom")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    self.assertIsNone(verifier.before)
    session.exec_error = None
    result = await verifier.verify("done")
    self.assertFalse(result.provenance_known)
    by = {os.path.basename(c.path): c for c in result.checks}
    self.assertEqual(by["in.json"].state, "unchecked")  # an error, but not a failure
    self.assertIn("bad_json", codes(by["in.json"]))
    self.assertTrue(by["in.json"].uncertain)
    self.assertEqual(by["gone.csv"].state, "failed")  # absent either way
    self.assertEqual(result.status, v.FAILED)

  async def test_snapshot_failure_with_only_the_uncertain_file_is_partial(self):
    fakes.put(self.wd, "in.json", "{ broken")
    session = self.session(f"Input is {self.wd}/in.json")
    session.exec_error = RuntimeError("boom")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    session.exec_error = None
    result = await verifier.verify("done")
    self.assertEqual(result.status, v.PARTIAL)
    self.assertFalse(result.verified)

  async def test_snapshot_failure_with_a_valid_file_still_passes(self):
    fakes.put(self.wd, "in.csv", "a\n1\n")
    session = self.session(f"{self.wd}/in.csv")
    session.exec_error = RuntimeError("boom")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    session.exec_error = None
    self.assertEqual((await verifier.verify("done")).status, v.PASSED)

  async def test_unknown_stat_fields_make_an_existing_file_uncertain(self):
    ins = f"Fill in {self.wd}/t.csv"
    fakes.put(self.wd, "t.csv", "a\n1\n")
    session = self.session(ins)
    session.exec_filter = lambda out: re.sub(r"(?m)^(P\t\S+ \S+ \S+ \S+) \S+ \S+", r"\1 ? ?", out)
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    fakes.put(self.wd, "t.csv", b"\x00\x00\x00\x00")  # same 4 bytes: only ctime/inode could tell
    result = await verifier.verify("done")
    self.assertTrue(result.checks[0].uncertain, result.checks[0])
    self.assertEqual(result.status, v.PARTIAL)  # never a definite failure

  async def test_incomplete_stat_output_is_an_error_never_missing(self):
    fakes.put(self.wd, "a.csv", "a\n1\n")
    session = self.session(f"{self.wd}/a.csv")
    session.exec_filter = lambda out: ""
    result = await v.DeliverableVerifier(session).verify("done")
    self.assertEqual(result.status, v.ERRORED)
    self.assertFalse(any("missing" in c for chk in result.checks for c in codes(chk)))

  async def test_unreported_path_is_unchecked_not_missing(self):
    fakes.put(self.wd, "a.csv", "a\n1\n")
    session = self.session(f"{self.wd}/a.csv")
    session.exec_filter = lambda out: "\n".join(
        line for line in out.splitlines() if not line.startswith("P\t"))
    result = await v.DeliverableVerifier(session).verify("done")
    self.assertEqual(result.checks[0].state, "unchecked")
    self.assertEqual(result.status, v.PARTIAL)
    self.assertNotIn("missing_deliverable", codes(result.checks[0]))

  async def test_input_removed_by_the_run_only_warns(self):
    path = f"{self.wd}/in.csv"
    fakes.put(self.wd, "in.csv", "a\n1\n")
    session = self.session(f"Convert {path}")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    os.unlink(path)
    result = await verifier.verify("done")
    self.assertEqual(result.checks[0].state, "warning")
    self.assertIn("removed_by_run", codes(result.checks[0]))
    self.assertNotEqual(result.status, v.FAILED)

  async def test_stat_script_handles_gnu_and_bsd_syntax(self):
    path = fakes.put(self.wd, "a.csv", "a\n1\n")
    shim = self.outside_dir()
    gnu = ('#!/bin/sh\ncase "$*" in *" -f "*) exit 1;; esac\n'
           'case "$*" in *"-c %s /"*|*"-c %s /") echo 1;; *) echo "7 100 200 300";; esac\n')
    bsd = ('#!/bin/sh\ncase "$*" in *" -c "*) echo "illegal option -- c" >&2; exit 1;; esac\n'
           'echo "7 100 200 300"\n')
    for flavour, script in (("gnu", gnu), ("bsd", bsd)):
      with open(os.path.join(shim, "stat"), "w") as f:
        f.write(script)
      os.chmod(os.path.join(shim, "stat"), os.stat(os.path.join(shim, "stat")).st_mode | stat.S_IEXEC)
      session = self.session(f"{path}")
      session.path_prefix = shim
      listing = v.parse_listing((await session.exec(v.stat_command([path], self.wd)))["output"])
      st = listing.stats[path]
      self.assertEqual((st.size, st.mtime, st.ctime, st.inode), (7, 100, 200, 300), flavour)

  async def test_stat_command_survives_awkward_names(self):
    name = "we ird'name.csv"
    path = fakes.put(self.wd, name, "a\n")
    out = await fakes.run_bash(v.stat_command([path, f"{self.wd}/none.csv"], self.wd), self.wd)
    listing = v.parse_listing(out["output"])
    self.assertTrue(listing.complete)
    self.assertEqual(listing.stats[path].kind, "f")
    self.assertEqual(listing.stats[path].size, 2)
    self.assertEqual(listing.stats[f"{self.wd}/none.csv"].kind, "-")
    self.assertEqual(listing.workdir_real, self.wd)

  # --- F6: workspace and symlinks -----------------------------------------------
  async def test_symlink_inside_the_workspace_is_validated_with_a_warning(self):
    real = fakes.put(self.wd, "real/data.csv", "a\n1\n")
    session = self.session(f"Save {self.wd}/link.csv")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    os.symlink(real, f"{self.wd}/link.csv")
    result = await verifier.verify("done")
    self.assertIn("symlink", codes(result.checks[0]))
    self.assertEqual(result.status, v.PASSED_WITH_WARNINGS)
    self.assertIn(f"{self.wd}/link.csv", session.read_calls)

  async def test_symlink_pointing_outside_is_never_read(self):
    out = fakes.put(self.outside_dir(), "secret.csv", "a,b\n1,2\n")
    session = self.session(f"Save {self.wd}/link_out.csv")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    os.symlink(out, f"{self.wd}/link_out.csv")
    result = await verifier.verify("done")
    check = result.checks[0]
    self.assertEqual(session.read_calls, [])
    self.assertEqual(check.state, "unchecked")
    self.assertLessEqual({"outside_workspace", "symlink"} - codes(check), {"symlink"})
    self.assertIn("outside_workspace", codes(check))
    self.assertEqual(result.status, v.PARTIAL)

  async def test_symlinked_directory_leading_outside_is_never_read(self):
    outdir = self.outside_dir()
    fakes.put(outdir, "f.csv", "a\n1\n")
    session = self.session(f"Save {self.wd}/linkdir/f.csv")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    os.symlink(outdir, f"{self.wd}/linkdir")
    result = await verifier.verify("done")
    self.assertEqual(session.read_calls, [])
    self.assertIn("outside_workspace", codes(result.checks[0]))

  async def test_dotdot_path_leaving_the_workspace_is_never_read(self):
    outdir = self.outside_dir()
    fakes.put(outdir, "f.csv", "a\n1\n")
    rel = os.path.relpath(f"{outdir}/f.csv", self.wd)
    self.assertIn("..", rel)
    session = self.session(f"Save {self.wd}/{rel}")
    result = await v.DeliverableVerifier(session).verify("done")
    self.assertEqual(session.read_calls, [])
    self.assertEqual(result.checks[0].state, "unchecked")

  async def test_dotdot_path_staying_inside_is_checked(self):
    session = self.session(f"Save {self.wd}/sub/../r.csv")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    os.makedirs(f"{self.wd}/sub")
    fakes.put(self.wd, "r.csv", "a\n1\n")
    self.assertEqual((await verifier.verify("done")).status, v.PASSED)

  async def test_named_path_outside_the_workspace_is_not_inspected(self):
    other = fakes.put(self.outside_dir(), "r.csv", "a\n1\n")
    session = self.session(f"Save {other}")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    result = await verifier.verify("done")
    self.assertEqual(session.read_calls, [])
    self.assertIn("not_inspected", codes(result.checks[0]))
    self.assertEqual(result.status, v.PARTIAL)

  async def test_claimed_path_outside_the_workspace_is_not_inspected(self):
    other = fakes.put(self.outside_dir(), "r.csv", "a\n1\n")
    session = self.session("Write a memo.")
    result = await v.DeliverableVerifier(session).verify(f"I wrote {other}")
    self.assertEqual(session.read_calls, [])
    self.assertEqual(result.status, v.NO_DELIVERABLES)
    self.assertEqual(result.checks[0].state, "unchecked")

  async def test_dangling_symlink_is_a_failed_deliverable(self):
    session = self.session(f"Save {self.wd}/d.csv")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    os.symlink(f"{self.wd}/nowhere.csv", f"{self.wd}/d.csv")
    result = await verifier.verify("done")
    self.assertIn("dangling_symlink", codes(result.checks[0]))
    self.assertEqual(result.status, v.FAILED)

  async def test_fifo_is_reported_empty_without_hanging(self):
    session = self.session(f"Save {self.wd}/pipe.txt")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    os.mkfifo(f"{self.wd}/pipe.txt")
    start = time.monotonic()
    result = await verifier.verify("done")
    self.assertLess(time.monotonic() - start, 3)
    self.assertEqual(session.read_calls, [])
    self.assertEqual(result.status, v.FAILED)

  async def test_diagnostics_never_contain_file_content_or_names(self):
    _, _, result = await self.flow(
        f"Save {self.wd}/a.json {self.wd}/b.csv",
        {"a.json": "{TOP-SECRET-VALUE", "b.csv": b"x,TOP-SECRET-VALUE\x00"})
    blob = json.dumps(result.to_dict()) + result.summary()
    self.assertNotIn("TOP-SECRET", blob)
    session = self.session(f"{self.wd}/a.csv")
    session.exec_error = RuntimeError("TOP-SECRET-VALUE in a message")
    errored = await v.DeliverableVerifier(session).verify("done")
    self.assertEqual(errored.status, v.ERRORED)
    self.assertNotIn("TOP-SECRET", errored.reason)

  # --- general behaviour, unchanged from the first version -------------------------
  async def test_validator_crash_is_unchecked_and_never_passed(self):
    path = f"{self.wd}/a.csv"
    session = self.session(f"Save {path}")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    fakes.put(self.wd, "a.csv", "a\n1\n")
    original = formats.VALIDATORS["csv"]
    formats.VALIDATORS["csv"] = lambda d, t: 1 / 0
    self.addCleanup(formats.VALIDATORS.__setitem__, "csv", original)
    result = await verifier.verify("done")
    self.assertEqual(result.status, v.PARTIAL)
    self.assertFalse(result.verified)

  async def test_no_named_files_is_not_failure_or_pass(self):
    session, _, result = await self.flow("Write a short memo about beams.")
    self.assertEqual(result.status, v.NO_DELIVERABLES)
    self.assertFalse(result.verified)
    self.assertEqual(session.exec_calls, 0)

  async def test_claimed_file_problems_only_warn(self):
    claimed = fakes.put(self.wd, "claimed.json", "{")
    final = f"Wrote {claimed} and {self.wd}/ghost.pdf"
    _, _, result = await self.flow("Write a memo.", final=final)
    self.assertEqual(result.status, v.NO_DELIVERABLES)
    self.assertEqual({c.state for c in result.checks}, {"warning"})
    self.assertIn("claimed_but_missing", {i.code for c in result.checks for i in c.issues})

  async def test_unrelated_files_are_never_touched(self):
    other = fakes.put(self.wd, "other/secret.csv", "do-not-read\n")
    session = self.session(f"Write {self.wd}/mine.csv")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    fakes.put(self.wd, "mine.csv", "a\n1\n")
    await verifier.verify("done")
    self.assertNotIn(other, session.read_calls)

  async def test_internal_error_never_raises(self):
    session = self.session(f"Save {self.wd}/a.csv")
    session.exec_error = RuntimeError("container gone")
    result = await v.DeliverableVerifier(session).verify("done")
    self.assertEqual(result.status, v.ERRORED)
    self.assertFalse(result.verified)

  async def test_skipped_when_task_time_is_nearly_up(self):
    _, _, result = await self.flow(f"{self.wd}/a.csv", time_left=10)
    self.assertEqual(result.status, v.SKIPPED)
    self.assertFalse(result.verified)

  async def test_timeout_keeps_partial_checks_and_is_not_verified(self):
    session = self.session(f"{self.wd}/a.csv")
    verifier = v.DeliverableVerifier(session, timeout_sec=0.3)
    await verifier.snapshot()
    fakes.put(self.wd, "a.csv", "a\n1\n")
    session.read_delay = 5
    start = time.monotonic()
    result = await verifier.verify("done")
    self.assertLess(time.monotonic() - start, 2)
    self.assertEqual(result.status, v.TIMED_OUT)
    self.assertFalse(result.verified)

  async def test_cancellation_stops_verification_promptly(self):
    session = self.session(f"{self.wd}/a.csv")
    verifier = v.DeliverableVerifier(session)
    await verifier.snapshot()
    fakes.put(self.wd, "a.csv", "a\n1\n")
    session.read_delay = 5
    asyncio.get_running_loop().call_later(0.2, session.cancelled.set)
    start = time.monotonic()
    result = await verifier.verify("done")
    self.assertLess(time.monotonic() - start, 2)
    self.assertEqual(result.status, v.CANCELLED)
    self.assertFalse(result.verified)

  async def test_task_cancellation_propagates(self):
    fakes.put(self.wd, "a.csv", "a\n1\n")
    session = self.session(f"{self.wd}/a.csv")
    session.read_delay = 5
    task = asyncio.ensure_future(v.DeliverableVerifier(session).verify("done"))
    await asyncio.sleep(0.2)
    task.cancel()
    with self.assertRaises(asyncio.CancelledError):
      await task

  async def test_run_logs_summary_and_json(self):
    session = self.session(f"{self.wd}/nope.csv")
    await v.DeliverableVerifier(session).run("done")
    self.assertTrue(session.logs[0].startswith("verification: failed"))
    self.assertTrue(session.logs[1].startswith("verification-result: {"))

  # --- F7: resources ---------------------------------------------------------------
  async def test_stuck_validator_thread_cannot_delay_completion(self):
    session = self.session(f"{self.wd}/a.csv")
    verifier = v.DeliverableVerifier(session, timeout_sec=0.5)
    await verifier.snapshot()
    fakes.put(self.wd, "a.csv", "a\n1\n")
    original = formats.VALIDATORS["csv"]
    formats.VALIDATORS["csv"] = lambda d, t: (time.sleep(4), [])[1]
    self.addCleanup(formats.VALIDATORS.__setitem__, "csv", original)
    start = time.monotonic()
    result = await verifier.verify("done")
    self.assertLess(time.monotonic() - start, 2)
    self.assertEqual(result.status, v.TIMED_OUT)

  async def test_large_csv_does_not_starve_the_event_loop(self):
    data = (b"1,2,3,4,5\n" * 900_000)[:8_000_000]
    gaps, stop = [], False

    async def ticker():
      last = time.monotonic()
      while not stop:
        await asyncio.sleep(0.01)
        now = time.monotonic()
        gaps.append(now - last - 0.01)
        last = now
    task = asyncio.create_task(ticker())
    issues = await asyncio.to_thread(formats.validate, "csv", data)
    stop = True
    await task
    self.assertEqual(issues, [])
    self.assertLess(max(gaps), 1.0)

  async def test_oversized_python_file_is_unchecked_not_parsed(self):
    big = b"x = 1\n" * (formats.SIZE_LIMITS["py"] // 6 + 100)
    _, _, result = await self.flow(f"Save {self.wd}/big.py", {"big.py": big})
    self.assertEqual(result.status, v.PARTIAL)
    self.assertIn("too_large_to_check", codes(result.checks[0]))


if __name__ == "__main__":
  unittest.main()
