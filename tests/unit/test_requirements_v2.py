"""Tests for V2: requirement extraction, evidence, evaluation, judge, report, orchestration."""

import asyncio
import json
import unittest
import zlib

from ple.verification.v2 import evaluator as evl
from ple.verification.v2 import evidence as ev
from ple.verification.v2 import judge as jdg
from ple.verification.v2 import report as rpt
from ple.verification.v2 import verifier as rv
from ple.verification.v2 import requirements as rq
from ple.verification.v1 import verifier as v
from tests.fixtures import fakes
from tests.unit.test_verification import AsyncCase


def ex(text, wd="/app"):
  return rq.extract_requirements(text, wd)


def by_path(rs, path):
  return [r for r in rs.requirements if r.deliverable_path == path]


class ExtractionTest(unittest.TestCase):

  def test_deliverables_and_sections(self):
    rs = ex("Write /app/out/report.md containing sections: Design Basis, Load Combinations and Shear Check.")
    self.assertEqual(len(by_path(rs, "/app/out/report.md")), 1)
    heads = [r for r in rs.requirements if r.expected_evidence == "heading"]
    self.assertEqual(len(heads), 3)
    self.assertTrue(all(r.designation == "mandatory" for r in heads))

  def test_alternatives_share_group(self):
    rs = ex("Save results to /app/a.xlsx or /app/a.csv.")
    reqs = [r for r in rs.requirements if r.category == "deliverable"]
    self.assertEqual(len(reqs), 2)
    self.assertIsNotNone(reqs[0].alternative_group)
    self.assertEqual(reqs[0].alternative_group, reqs[1].alternative_group)

  def test_negation_is_prohibited_and_not_blocking(self):
    rs = ex("Write /app/out/r.md. Do not create /app/out/notes.md.")
    neg = by_path(rs, "/app/out/notes.md")
    self.assertEqual(neg[0].polarity, "prohibited")
    self.assertFalse(neg[0].blocking)

  def test_examples_are_not_mandatory(self):
    rs = ex("Include a sketch (e.g. a bending moment diagram).")
    self.assertFalse(any("bending moment diagram" in " ".join(r.terms) for r in rs.requirements if r.blocking))

  def test_conditional(self):
    rs = ex("Include a wind check if the beam is in an exposed location.")
    cond = [r for r in rs.requirements if r.condition]
    self.assertTrue(cond)
    self.assertEqual(cond[0].designation, "conditional")
    self.assertFalse(cond[0].blocking)

  def test_recommended_not_blocking(self):
    rs = ex("You should ideally add a sketch.")
    self.assertTrue(all(not r.blocking for r in rs.requirements))

  def test_vague_is_flagged_ambiguous(self):
    rs = ex("Provide appropriate documentation as needed.")
    self.assertTrue(any(r.ambiguities for r in rs.requirements))

  def test_numeric_unit_and_standard(self):
    rs = ex("Report the deflection in mm. Comply with Eurocode 3 (EN 1993-1-1).")
    self.assertTrue(any("mm" in r.units for r in rs.requirements))
    self.assertTrue(any(r.expected_evidence == "reference" for r in rs.requirements))

  def test_no_invented_requirements(self):
    rs = ex("The beam spans 6 m and carries 10 kN/m. Thank you.")
    self.assertEqual([r for r in rs.requirements if r.blocking], [])

  def test_json_roundtrip_and_redaction(self):
    rs = ex("Write /app/r.md containing sections: Design Basis and Shear Check.")
    self.assertEqual(rq.RequirementSet.from_dict(json.loads(rs.to_json())).to_dict(), rs.to_dict())
    redacted = json.dumps(rs.to_dict(detail=False))
    self.assertNotIn("Design Basis", redacted)

  def test_cap(self):
    text = "\n".join(f"- Provide analysis number{i} widget{i} report" for i in range(400))
    rs = ex(text)
    self.assertLessEqual(len(rs.requirements), rq.MAX_REQUIREMENTS)


class EvidenceTest(unittest.TestCase):

  def doc(self, ext, data, truncated=False):
    return ev.extract_document("/app/f." + ext, ext, data, truncated)

  def test_markdown_headings(self):
    d = self.doc("md", b"# Design Basis\n\nSpan 6 m.\n\n## Shear Check\nOK\n")
    kinds = [(u.kind, u.text) for u in d.units]
    self.assertIn(("heading", "Design Basis"), kinds)
    self.assertEqual(d.status, ev.INSPECTED)

  def test_csv_and_json_and_html(self):
    self.assertTrue(self.doc("csv", b"a,b\n1,2\n").units)
    self.assertTrue(any("depth" in u.text for u in self.doc("json", b'{"beam_depth": 450}').units))
    self.assertTrue(any("Hello" in u.text for u in self.doc("html", b"<h1>Hello</h1><script>x</script>").units))

  def test_docx_xlsx(self):
    d = self.doc("docx", fakes.make_docx("Shear Check"))
    self.assertIn("Shear Check", [u.text for u in d.units])
    self.assertEqual(self.doc("xlsx", fakes.make_xlsx()).status, ev.INSPECTED)

  def test_pdf_text_page_mapping(self):
    stream = b"BT (Bending Check) Tj ET BT [(Utilisation ) -300 (0.82)] TJ ET"
    z = zlib.compress(stream)
    pdf = (b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
           b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
           b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\nendobj\n"
           b"4 0 obj\n<< /Filter /FlateDecode /Length " + str(len(z)).encode() + b" >>\nstream\n" + z +
           b"\nendstream\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n")
    d = self.doc("pdf", pdf)
    self.assertTrue(any("Bending Check" in u.text for u in d.units), d.notes)
    self.assertTrue(all(u.locator == "page 1" for u in d.units))

  def test_unsupported_and_unreadable_are_flagged(self):
    self.assertEqual(self.doc("png", fakes.make_png()).status, ev.UNSUPPORTED)
    self.assertEqual(self.doc("pdf", fakes.make_pdf()).status, ev.UNSUPPORTED)  # no text
    self.assertEqual(self.doc("dwg", b"AC1015").status, ev.UNSUPPORTED)
    self.assertEqual(self.doc("json", b"{bad").status, ev.UNREADABLE)
    self.assertEqual(ev.extract_document("/x", "md", None).status, ev.NOT_RETAINED)

  def test_truncated_is_partial(self):
    self.assertEqual(self.doc("md", b"# A\n", truncated=True).status, ev.PARTIAL)

  def test_corrupt_zip_never_raises(self):
    self.assertIn(self.doc("docx", b"PK\x03\x04junk").status, (ev.UNREADABLE, ev.PARTIAL))

  def test_unit_cap(self):
    d = self.doc("csv", ("x\n" * (ev.MAX_UNITS + 10)).encode())
    self.assertEqual(len(d.units), ev.MAX_UNITS)
    self.assertEqual(d.status, ev.PARTIAL)

  def test_excerpt_bounded(self):
    req = ex("Report the deflection in mm.").requirements[0]
    d = self.doc("md", b"Deflection " + b"x " * 500 + b"12.5 mm")
    es = ev.collect_evidence(req, [d])
    self.assertTrue(all(len(e.excerpt) <= ev.MAX_EXCERPT_CHARS for e in es.evidence))


def reqs_of(text):
  rs = ex(text)
  return rs, {r.id: r for r in rs.requirements}


class EvaluatorTest(unittest.TestCase):

  def run_eval(self, instruction, md, checks=None):
    rs = ex(instruction)
    doc = ev.extract_document("/app/r.md", "md", md.encode())
    return rs, evl.evaluate_requirements(rs, checks or {}, [doc], {})

  def status_of(self, rs, results, pred):
    return [x.status for r, x in zip(rs.requirements, results) if pred(r)]

  def test_heading_satisfied_and_absent_missing(self):
    ins = "Write /app/r.md containing sections: Design Basis and Shear Check."
    rs, res = self.run_eval(ins, "# Design Basis\ntext\n")
    st = self.status_of(rs, res, lambda r: r.expected_evidence == "heading")
    self.assertEqual(st, [evl.SATISFIED, evl.MISSING])

  def test_mention_is_not_satisfaction(self):
    rs, res = self.run_eval("Include sections: Shear Check.", "We did not do anything about shear here.\n")
    st = self.status_of(rs, res, lambda r: r.expected_evidence == "heading")
    self.assertEqual(st, [evl.INCONCLUSIVE])

  def test_numeric_needs_value_and_unit(self):
    ins = "Calculate the maximum deflection in mm."
    _, a = self.run_eval(ins, "Maximum deflection: 12.4 mm\n")
    _, b = self.run_eval(ins, "Maximum deflection is discussed below.\n")
    _, c = self.run_eval(ins, "Maximum deflection: 12.4 inches\n")
    self.assertEqual(a[0].status, evl.SATISFIED)
    self.assertEqual(b[0].status, evl.INCONCLUSIVE)
    self.assertEqual(c[0].status, evl.INCONCLUSIVE)

  def test_no_correctness_claim_in_reasons(self):
    _, a = self.run_eval("Calculate the maximum deflection in mm.", "Maximum deflection: 999999 mm\n")
    self.assertEqual(a[0].status, evl.SATISFIED)  # reported, not validated
    self.assertNotIn("correct", a[0].reason)

  def test_conditional_undecided_vs_na_vs_satisfied(self):
    ins = "Include a wind check if the beam is exposed."
    _, und = self.run_eval(ins, "Nothing relevant.\n")
    _, na = self.run_eval(ins, "Wind check: not applicable, beam is sheltered.\n")
    _, ok = self.run_eval(ins, "# Wind check\nWind pressure 0.6 kN/m2\n")
    self.assertEqual(und[0].status, evl.INCONCLUSIVE)
    self.assertEqual(und[0].reason, "condition_undecided")
    self.assertEqual(na[0].status, evl.NOT_APPLICABLE)
    self.assertEqual(ok[0].status, evl.SATISFIED)

  def test_ambiguous_never_missing(self):
    rs, res = self.run_eval("Provide appropriate documentation as needed.", "unrelated\n")
    self.assertNotIn(evl.MISSING, [r.status for r in res])

  def test_unsupported_document_is_inconclusive_not_missing(self):
    rs = ex("Include sections: Shear Check.")
    doc = ev.extract_document("/app/r.png", "png", fakes.make_png())
    res = evl.evaluate_requirements(rs, {}, [doc], {})
    self.assertEqual(res[0].status, evl.INCONCLUSIVE)

  def test_partial_document_cannot_prove_missing(self):
    rs = ex("Include sections: Shear Check.")
    doc = ev.extract_document("/app/r.md", "md", b"# Other\n", truncated=True)
    self.assertEqual(evl.evaluate_requirements(rs, {}, [doc], {})[0].status, evl.INCONCLUSIVE)

  def test_negated_not_applicable(self):
    rs = ex("Write /app/r.md. Do not create /app/n.md.")
    res = evl.evaluate_requirements(rs, {}, [], {})
    neg = [x for r, x in zip(rs.requirements, res) if r.polarity == "prohibited"]
    self.assertEqual(neg[0].status, evl.NOT_APPLICABLE)

  def test_v1_failure_cannot_be_overridden(self):
    rs = ex("Write /app/r.md.")
    check = v.FileCheck("/app/r.md", "instruction", "failed", "md", 0, True, True)
    res = evl.evaluate_requirements(rs, {"/app/r.md": check}, [], {})
    self.assertNotEqual(res[0].status, evl.SATISFIED)
    res[0].status = evl.SATISFIED
    with self.assertRaises(AssertionError):
      evl.apply_v1_floor(res, rs, {"/app/r.md": check})

  def test_alternative_group(self):
    rs = ex("Save to /app/a.xlsx or /app/a.csv.")
    ok = v.FileCheck("/app/a.csv", "instruction", "ok", "csv", 5, True, True)
    gone = v.FileCheck("/app/a.xlsx", "instruction", "failed", "xlsx", None, True, False)
    res = evl.evaluate_requirements(rs, {"/app/a.csv": ok, "/app/a.xlsx": gone}, [], {})
    got = {r.deliverable_path: x.status for r, x in zip(rs.requirements, res) if r.category == "deliverable"}
    self.assertEqual(got, {"/app/a.xlsx": evl.NOT_APPLICABLE, "/app/a.csv": evl.SATISFIED})


class JudgeTest(unittest.IsolatedAsyncioTestCase):

  class Fake:
    model = "fake-judge"

    def __init__(self, reply=None, exc=None, delay=0.0):
      self.reply, self.exc, self.delay, self.calls = reply, exc, delay, 0

    async def complete(self, system, user, max_tokens, timeout):
      self.calls += 1
      if self.delay:
        await asyncio.sleep(self.delay)
      if self.exc:
        raise self.exc
      reply = self.reply(user) if callable(self.reply) else self.reply
      return jdg.JudgeReply(reply, 100, 20)

  def setup_case(self):
    rs = ex("Include sections: Shear Check.")
    doc = ev.extract_document("/app/r.md", "md", b"We checked shear in passing.\n")
    return rs, evl.evaluate_requirements(rs, {}, [doc], {})

  def test_parse_strict(self):
    ok = '{"results":[{"id":"R001","status":"satisfied","evidence_refs":[0],"uncertainty":"low","note":"x"}]}'
    self.assertIn("R001", jdg.parse_verdicts(ok, {"R001": 1}))
    for bad in ["nope", "[]", '{"results":[],"x":1}',
                ok.replace('"R001"', '"R009"'), ok.replace("[0]", "[5]"),
                ok.replace('"low"', '"sure"'), ok.replace('"satisfied"', '"great"'),
                ok.replace('"x"', '"' + "y" * 300 + '"'), ok.replace(',"note":"x"', "")]:
      with self.assertRaises(jdg.JudgeFormatError):
        jdg.parse_verdicts(bad, {"R001": 1})

  async def test_upgrade_with_citation(self):
    rs, res = self.setup_case()
    self.assertEqual(res[0].status, evl.INCONCLUSIVE)
    fake = self.Fake('{"results":[{"id":"R001","status":"satisfied","evidence_refs":[0],"uncertainty":"low","note":"ok"}]}')
    rec = await jdg.run_judge(fake, rs, res, 5)
    self.assertEqual(res[0].status, evl.SATISFIED)
    self.assertEqual(res[0].source, "llm")
    self.assertEqual(res[0].deterministic_status, evl.INCONCLUSIVE)
    self.assertEqual((rec.accepted, rec.calls, rec.input_tokens), (1, 1, 100))

  async def test_missing_suggestion_not_applied_and_high_uncertainty_rejected(self):
    for status, unc in (("missing", "low"), ("satisfied", "high")):
      rs, res = self.setup_case()
      fake = self.Fake(json.dumps({"results": [{"id": "R001", "status": status, "evidence_refs": [0], "uncertainty": unc, "note": ""}]}))
      await jdg.run_judge(fake, rs, res, 5)
      self.assertEqual(res[0].status, evl.INCONCLUSIVE)
      self.assertEqual(res[0].llm["suggested"], status)

  async def test_failures_leave_results_untouched(self):
    for fake in (self.Fake("garbage"), self.Fake(exc=RuntimeError("boom")), self.Fake("{}", delay=2)):
      rs, res = self.setup_case()
      rec = await jdg.run_judge(fake, rs, res, 0.2)
      self.assertEqual(res[0].status, evl.INCONCLUSIVE)
      self.assertEqual(len(rec.errors), 1)

  async def test_bounded_calls_and_ineligible_not_sent(self):
    text = "\n".join(f"Include sections: Topic{i}." for i in range(40))
    rs = ex(text)
    doc = ev.extract_document("/app/r.md", "md", ("\n\n".join(f"topic{i} mentioned in text here" for i in range(40))).encode())
    res = evl.evaluate_requirements(rs, {}, [doc], {})
    fake = self.Fake('{"results":[]}')
    await jdg.run_judge(fake, rs, res, 5)
    self.assertLessEqual(fake.calls, jdg.MAX_CALLS)
    # a requirement with no evidence (missing) is never sent
    rs2 = ex("Include sections: Zebra.")
    res2 = evl.evaluate_requirements(rs2, {}, [ev.extract_document("/app/r.md", "md", b"# Other\n")], {})
    self.assertEqual(jdg.select_candidates(rs2, res2), [])


class OrchestrationTest(AsyncCase):

  async def v2(self, instruction, files, judge=None, final="done", session_kw=None, **kw):
    session, verifier, _ = await self.flow(instruction, files=files, **(session_kw or {}))
    v1 = await verifier.run(final)
    ver = rv.RequirementVerifier(session, verifier, judge, **kw)
    return session, v1, await ver.run(final, v1)

  async def test_end_to_end_and_axes(self):
    ins = f"Write {self.wd}/r.md containing sections: Design Basis and Shear Check. Report deflection in mm."
    session, v1, rep = await self.v2(ins, {"r.md": "# Design Basis\nDeflection: 12 mm\n"})
    d = rep.to_dict()
    self.assertEqual(d["axes"]["engineering"]["level"], "not_established")
    self.assertEqual(rep.level(), rpt.INCOMPLETE)  # Shear Check missing
    self.assertEqual(d["v1"]["status"], v1.status)
    self.assertTrue(any("verification-v2:" in x for x in session.logs))

  async def test_log_redacts_task_content_by_default(self):
    ins = f"Write {self.wd}/r.md containing sections: Zebra Stripes."
    session, _, rep = await self.v2(ins, {"r.md": "# Zebra Stripes\nsecret-payload-123\n"})
    logs = " ".join(session.logs)
    self.assertNotIn("Zebra", logs.split("verification-v2-result:")[1])
    self.assertNotIn("secret-payload", logs)
    session2, _, _ = await self.v2(ins, {"r.md": "# Zebra Stripes\nx\n"}, detail=True)
    self.assertIn("Zebra", " ".join(session2.logs))

  async def test_v1_failed_file_is_not_evidence(self):
    ins = f"Write {self.wd}/r.json containing sections: Shear Check."
    _, v1, rep = await self.v2(ins, {"r.json": '{"shear check": "x"'})  # invalid JSON
    self.assertEqual(v1.status, v.FAILED)
    self.assertNotIn(evl.SATISFIED, [r.status for r in rep.results])

  async def test_workspace_containment(self):
    other = self.outside_dir()
    fakes.put(other, "secret.md", "# Shear Check\n")
    ins = f"Write {other}/secret.md containing sections: Shear Check."
    session, _, rep = await self.v2(ins, {})
    self.assertEqual(session.read_calls, [])
    self.assertNotIn(evl.SATISFIED, [r.status for r in rep.results if r.category == "required_content"])

  async def test_no_extra_container_reads_by_v2(self):
    ins = f"Write {self.wd}/r.md containing sections: Shear Check."
    session, verifier, _ = await self.flow(ins, files={"r.md": "# Shear Check\n"})
    v1 = await verifier.run("done")
    reads, execs = len(session.read_calls), session.exec_calls
    await rv.RequirementVerifier(session, verifier).run("done", v1)
    self.assertEqual((len(session.read_calls), session.exec_calls), (reads, execs))

  async def test_large_file_partial(self):
    ins = f"Write {self.wd}/big.md containing sections: Shear Check."
    session, verifier, _ = await self.flow(ins, files={"big.md": "# Other\n"})
    v1 = await verifier.run("done")
    verifier.contents[f"{self.wd}/big.md"] = (b"# Other\n", True)
    rep = await rv.RequirementVerifier(session, verifier).run("done", v1)
    heads = [r for r in rep.results if r.category == "required_content"]
    self.assertTrue(all(r.status != evl.MISSING for r in heads))

  async def test_judge_failure_keeps_deterministic_results(self):
    ins = f"Write {self.wd}/r.md containing sections: Shear Check."
    judge = JudgeTest.Fake(exc=RuntimeError("down"))
    _, _, rep = await self.v2(ins, {"r.md": "shear mentioned\n"}, judge=judge)
    self.assertEqual(rep.status, "ok")
    self.assertIn("judge:call_failed:RuntimeError", rep.errors)

  async def test_judge_usage_reported(self):
    ins = f"Write {self.wd}/r.md containing sections: Shear Check."
    judge = JudgeTest.Fake('{"results":[{"id":"R002","status":"satisfied","evidence_refs":[0],"uncertainty":"low","note":""}]}')
    session, _, rep = await self.v2(ins, {"r.md": "shear mentioned\n"}, judge=judge)
    self.assertEqual(session.usages, [("fake-judge", 100, 20)])
    self.assertEqual(rep.judge.model, "fake-judge")

  async def test_no_time_skips(self):
    ins = f"Write {self.wd}/r.md."
    session, verifier, _ = await self.flow(ins, files={"r.md": "x\n"})
    session._left = 10
    rep = await rv.RequirementVerifier(session, verifier).run("done", None)
    self.assertEqual((rep.status, rep.level()), ("skipped", rpt.NOT_ASSESSED))

  async def test_cancel_during_work(self):
    ins = f"Write {self.wd}/r.md."
    session, verifier, _ = await self.flow(ins, files={"r.md": "x\n"})
    v1 = await verifier.run("done")
    judge = JudgeTest.Fake('{"results":[]}', delay=5)
    ver = rv.RequirementVerifier(session, verifier, judge)
    orig = ver._work

    async def slow(*a):
      await asyncio.sleep(5)
    ver._work = slow
    session.cancelled.set()
    rep = await asyncio.wait_for(ver.run("done", v1), 3)
    self.assertEqual(rep.status, "cancelled")

  async def test_internal_error_is_contained(self):
    ins = f"Write {self.wd}/r.md."
    session, verifier, _ = await self.flow(ins, files={"r.md": "x\n"})
    v1 = await verifier.run("done")
    ver = rv.RequirementVerifier(session, verifier)

    async def boom(*a):
      raise ValueError("secret text")
    ver._work = boom
    rep = await ver.run("done", v1)
    self.assertEqual(rep.status, "error")
    self.assertNotIn("secret", json.dumps(rep.to_dict()))

  async def test_log_json_valid_and_bounded(self):
    rep = rpt.CombinedReport(status="ok", requirements=rq.RequirementSet([]))
    rep.results = [evl.RequirementResult(f"R{i}", "required_content", evl.MISSING, "x", blocking=True,
                   evidence=[ev.Evidence(f"R{i}", "/a", "line 1", "mention", "inspected", "e" * 150)] * 5) for i in range(400)]
    body = rep.to_log_dict(True)
    self.assertLessEqual(len(body), rpt.LOG_LIMIT)
    json.loads(body)

  def test_completeness_levels(self):
    def r(status, blocking=True):
      return evl.RequirementResult("R", "c", status, "x", blocking=blocking)
    self.assertEqual(rpt.completeness([r(evl.SATISFIED)]), rpt.ALL_ADDRESSED)
    self.assertEqual(rpt.completeness([r(evl.SATISFIED), r(evl.INCONCLUSIVE)]), rpt.INDETERMINATE)
    self.assertEqual(rpt.completeness([r(evl.SATISFIED), r(evl.MISSING)]), rpt.INCOMPLETE)
    self.assertEqual(rpt.completeness([r(evl.SATISFIED), r(evl.MISSING, False)]), rpt.ALL_ADDRESSED)


if __name__ == "__main__":
  unittest.main()
