"""Requirement extraction from a task instruction (verification V2).

Turns the instruction text into a structured `RequirementSet`. Extraction is
rule-based and deterministic: no model is called. It is deliberately
conservative:

- Only statements with an explicit directive (a modal like "must", an imperative
  verb, a requirement lead-in such as "Deliverables:") become requirements.
  Context sentences ("The beam spans 6 m") are not requirements.
- Examples ("e.g. ...", "such as ...") are recorded but never required.
- Negated outputs ("do not ...") get `polarity: prohibited`; "not required" and
  "no need to" get `polarity: not_required`. Neither is a requirement.
- "If/when/unless ..." clauses make a requirement `conditional`, with the
  condition recorded.
- "a or b" deliverable paths share an `alternative_group` (see `verification`);
  "a or b" content keeps both terms with `term_mode: any`.
- Vague or unresolved wording is recorded in `ambiguities` and lowers
  `confidence`; such requirements are never `blocking`.
- Nothing is inferred beyond the text: engineering requirements the instruction
  does not state are not invented. A path that is only mentioned, with no
  directive, is `origin: inferred`.

Limits: matching later relies on key terms, so synonyms are not understood, and
a sentence with several unrelated asks becomes one requirement unless a
directive verb or an explicit list ("including A, B and C") separates them.
"""

from __future__ import annotations

import dataclasses
import json
import posixpath
import re
from typing import Any

from ple.verification.v1 import verifier as verification

SCHEMA_VERSION = 1
MAX_REQUIREMENTS = 200
MAX_TERMS = 4  # key terms kept per requirement, matched against the deliverables
MAX_ITEM_WORDS = 8  # longest item taken from an enumeration

CATEGORIES = (
    "deliverable",  # a file the task asks for
    "required_content",  # a section, table, figure or topic the output must hold
    "engineering_calculation",  # a quantity to compute, size, check or analyse
    "numerical_constraint",  # a limit, bound, tolerance or target value
    "design_constraint",  # a code, standard, material, load or assumption to use
    "documentation",  # to document, justify, explain, cite or list
)
DESIGNATIONS = ("mandatory", "conditional")
ORIGINS = ("explicit", "inferred")
STRENGTHS = ("required", "recommended")
POLARITIES = ("required", "prohibited", "not_required")
EVIDENCE_TYPES = ("file", "heading", "text", "numeric_value", "reference", "unknown")
CONFIDENCES = ("high", "medium", "low")


@dataclasses.dataclass
class Source:
  """Where in the instruction a requirement came from."""

  start: int
  end: int
  quote: str  # the instruction text itself; kept out of the default trial log


@dataclasses.dataclass
class Condition:
  kind: str  # if, when, where, unless, in case
  text: str
  terms: list[str]
  negated: bool = False  # "unless": the requirement applies when this is false


@dataclasses.dataclass
class Requirement:
  """One requirement extracted from the instruction. See the module docstring."""

  id: str
  description: str
  category: str
  designation: str = "mandatory"
  origin: str = "explicit"
  strength: str = "required"
  polarity: str = "required"
  expected_evidence: str = "unknown"
  condition: Condition | None = None
  deliverable_path: str | None = None
  strong_path: bool = True
  alternative_group: str | None = None
  applies_to: list[str] = dataclasses.field(default_factory=list)
  terms: list[str] = dataclasses.field(default_factory=list)
  phrases: list[str] = dataclasses.field(default_factory=list)
  units: list[str] = dataclasses.field(default_factory=list)
  term_mode: str = "all"  # "any" when the text offers alternatives
  ambiguities: list[dict[str, str]] = dataclasses.field(default_factory=list)
  examples: list[str] = dataclasses.field(default_factory=list)
  confidence: str = "medium"
  source: Source = dataclasses.field(default_factory=lambda: Source(0, 0, ""))

  @property
  def blocking(self) -> bool:
    """True if its absence should make the output incomplete.

    Only explicit, required, unambiguous, unconditional requirements block.
    """
    return (
        self.origin == "explicit"
        and self.strength == "required"
        and self.polarity == "required"
        and self.designation == "mandatory"
        and not self.ambiguities
        and self.confidence != "low"
    )

  def to_dict(self, detail: bool = True) -> dict[str, Any]:
    """Returns the JSON form. `detail=False` drops instruction text.

    The redacted form is what goes to the trial log by default: task content is
    not logged unless asked for.
    """
    d = dataclasses.asdict(self)
    d["blocking"] = self.blocking
    if not detail:
      for key in ("description", "terms", "phrases", "examples", "applies_to"):
        d.pop(key, None)
      d["source"] = {"start": self.source.start, "end": self.source.end}
      d["ambiguities"] = [{"code": a["code"]} for a in self.ambiguities]
      d.pop("deliverable_path", None)
      if d["condition"]:
        d["condition"] = {"kind": d["condition"]["kind"], "negated": d["condition"]["negated"]}
    return d

  @classmethod
  def from_dict(cls, d: dict[str, Any]) -> Requirement:
    d = {k: v for k, v in d.items() if k != "blocking"}
    cond = d.pop("condition", None)
    src = d.pop("source", {"start": 0, "end": 0, "quote": ""})
    return cls(**d, condition=Condition(**cond) if cond else None, source=Source(**src))


@dataclasses.dataclass
class RequirementSet:
  """All requirements of one instruction, plus what was set aside."""

  requirements: list[Requirement] = dataclasses.field(default_factory=list)
  schema_version: int = SCHEMA_VERSION
  ignored_statements: int = 0  # context sentences that stated no requirement
  truncated: bool = False  # MAX_REQUIREMENTS was reached

  def to_dict(self, detail: bool = True) -> dict[str, Any]:
    return {
        "schema_version": self.schema_version,
        "requirements": [r.to_dict(detail) for r in self.requirements],
        "ignored_statements": self.ignored_statements,
        "truncated": self.truncated,
    }

  def to_json(self, detail: bool = True) -> str:
    return json.dumps(self.to_dict(detail), indent=2)

  @classmethod
  def from_dict(cls, d: dict[str, Any]) -> RequirementSet:
    return cls(
        [Requirement.from_dict(r) for r in d.get("requirements", [])],
        d.get("schema_version", SCHEMA_VERSION),
        d.get("ignored_statements", 0),
        d.get("truncated", False),
    )

  def get(self, requirement_id: str) -> Requirement | None:
    return next((r for r in self.requirements if r.id == requirement_id), None)


# --- Lexicon ------------------------------------------------------------------

_MANDATORY = re.compile(
    r"\b(?:must|shall|required|requires?|need(?:s|ed)? to|needed|has to|have to"
    r"|is to|are to|mandatory|you will|you are to)\b",
    re.I,
)
_RECOMMENDED = re.compile(
    r"\b(?:should|ideally|preferably|preferred|recommended?|optionally"
    r"|if possible|where possible|may|can also|consider|nice to have|try to)\b",
    re.I,
)
_NOT_REQUIRED = re.compile(
    r"\b(?:no need to|need not|not (?:required|necessary|needed)|optional)\b", re.I
)
_VERBS = (
    "include|provide|produce|create|prepare|write|generate|calculate|compute|determine|evaluate"
    "|estimate|derive|size|design|check|verify|confirm|ensure|document|describe|explain|justify"
    "|list|state|summari[sz]e|report|submit|deliver|save|export|draw|model|develop|select|specify"
    "|identify|assess|analy[sz]e|review|compare|tabulate|plot|annotate|label|cite|reference|use"
    "|follow|comply|apply|adopt|assume|build|compile|complete|fill|update|revise|convert|attach"
    "|add|show|present|demonstrate|define|run|perform|conduct|obtain|recommend|propose|map"
    "|detail|outline|quantify|sketch|schedule|name|store|output|put|place|assign|account|take"
    "|keep|maintain|limit|restrict|stay|remain|record|run|build|ensure"
)
_IMPERATIVE = re.compile(
    r"^\s*(?:(?:and|also|then|please|finally|next|first|second|third|lastly|additionally"
    r"|you\s+(?:must|should|need to|will|shall)|you)\s+)*(?:" + _VERBS + r")\b",
    re.I,
)
_LEAD_REQUIRED = re.compile(
    r"\b(?:deliverables?|requirements?|outputs?|submit|must|shall|include|required"
    r"|contents?|sections?)\b",
    re.I,
)
_DESCRIPTIVE_DELIVERABLE = re.compile(r"\b(?:deliverables?|submission|expected output)\b", re.I)
_ENUM_TRIGGER = re.compile(
    r"\b(?:containing|contains|contain|including|includes|include|comprising"
    r"|comprises|consisting of|covering|covers|cover|showing|shows|listing|lists"
    r"|that (?:includes?|contains?|covers?|shows?)|sections?)\s*:?\s+",
    re.I,
)
_EXAMPLE_PAREN = re.compile(
    r"\((?:[^()]*?)\b(?:e\.?g\.?|for example|for instance|such as)\b[^()]*\)", re.I
)
_EXAMPLE_TAIL = re.compile(r"\b(?:e\.?g\.?|for example|for instance|such as)\b[\s,:]*(.*)$", re.I)
_CONDITION_LEAD = re.compile(
    r"^\s*(?P<kind>if|when|whenever|where|unless|in case|in the event that|provided that)\b"
    r"\s*(?P<cond>[^,]+),\s*(?P<main>.+)$",
    re.I | re.S,
)
_CONDITION_TAIL = re.compile(
    r"^(?P<main>.+?),?\s+\b(?P<kind>if|unless|provided that|in case|whenever|when)\b"
    r"\s+(?P<cond>.+)$",
    re.I | re.S,
)
# "check if ..." / "determine whether ..." ask a question; they are not conditions
_QUESTION_VERBS = re.compile(
    r"(?:^|\b(?:to|and|then|please|also|must|should|shall|will)\s+)"
    r"(?:check|determine|verify|confirm|see|ensure|assess|decide|evaluate|state"
    r"|indicate|test|show|demonstrate|identify|establish)\s*$",
    re.I,
)
_AMBIGUOUS = (
    ("vague_term", re.compile(
        r"\b(?:appropriate(?:ly)?|suitable|suitably|adequate(?:ly)?|reasonable|reasonably"
        r"|as needed|as necessary|as required|if needed|where applicable|relevant|etc\.?"
        r"|and so on|any other|similar|proper(?:ly)?|sufficient(?:ly)?|best practice"
        r"|industry standard|as discussed|tbd|tbc|to be determined|good|optimal|optimi[sz]ed?)\b", re.I)),
    ("unresolved_reference", re.compile(
        r"^\s*(?:it|this|that|they|these|those|such)\b", re.I)),
)
_INPUT_CUE = re.compile(
    r"\b(?:read|reads|using|use|uses|load|from|given|input|inputs|based on|see|refer(?:ring)? to"
    r"|open|parse|data (?:in|from)|provided in|attached|supplied|template|reference)\b\s*\S*\s*$",
    re.I,
)
_OUTPUT_CUE = re.compile(
    r"\b(?:write|save|saved|produce|create|generate|export|deliver|output|store|put|place|submit"
    r"|prepare|to|as|into|named|called|results? in)\b\s*\S*\s*$",
    re.I,
)
_STANDARD = re.compile(
    r"\b(?:(?:EN|ISO|IEC|ASTM|AISC|ACI|ASCE|AASHTO|NFPA|IBC|IS|BS|DIN|CSA|NBC|IEEE|API|NEC|OSHA|AWS|ANSI)"
    r"[\s\-]?\d[\w.\-/]*|Eurocode\s*\d+|EC\s?\d\b)",
    re.I,
)
_UNITS = (
    "kN/m2|kN/m²|kN/m|kN·m|kNm|kN|MPa|GPa|kPa|Pa|N/mm²|N/mm2|N/m|N·m|Nm|mm²|mm2|mm|cm|km|m²|m2|m³|m3"
    "|kg/m3|kg/m³|kg|°C|degC|Hz|kW|MW|W|psi|ksi|kip|lbf|lb|ft|MJ|kJ|J|m/s|l/s|L/s|%"
)
_UNIT_AFTER_NUMBER = re.compile(r"(?<![\w.])\d[\d.,]*\s*(" + _UNITS + r")(?![A-Za-z])")
_UNIT_AFTER_IN = re.compile(r"\b(?:in|using|units? of)\s+(" + _UNITS + r")(?![A-Za-z])")
_NUMBER = re.compile(r"(?<![\w.])[-+]?\d+(?:[.,]\d+)?")
_CONSTRAINT = re.compile(
    r"(?:\bnot\s+(?:exceed|be\s+(?:more|greater|less|lower|higher))|\bexceeds?\b|\bno\s+(?:more|less|greater)\s+than"
    r"|\bat\s+(?:least|most)\b|\bminimum\b|\bmaximum\b|\bmin\.|\bmax\.|\bup\s+to\b|\bwithin\b"
    r"|\bbetween\b|\bbelow\b|\babove\b|\b(?:greater|less|more|lower|higher)\s+than\b|\bat\s+least\b"
    r"|[≤≥<>]|\btolerance\b|\blimit(?:ed)?\s+to\b|\bfactor\s+of\s+safety\b|\butili[sz]ation\b"
    r"|\bratio\b|\ballowable\b|\bpermissible\b)",
    re.I,
)
_CALC = re.compile(
    r"\b(?:calculat\w*|comput\w*|determin\w*|evaluat\w*|estimat\w*|deriv\w*|siz(?:e|ing)\b|analy[sz]\w*"
    r"|design\s+(?:the|a|an|for|of)\b|quantif\w*|check\b|verif(?:y|ication)\b|assess\w*|calculations?)\b",
    re.I,
)
_QUANTITIES = re.compile(
    r"\b(?:deflections?|stress(?:es)?|strains?|moments?|shear|loads?|forces?|reactions?|capacity"
    r"|buckling|stability|torque|pressures?|flow|head loss|power|energy|temperatures?|velocit\w+"
    r"|areas?|volumes?|mass|weights?|stiffness|frequenc\w+|settlement|bearing|utili[sz]ation"
    r"|efficiency|thickness|diameters?|lengths?|spans?|depths?|widths?|reinforcement|cost|quantit\w+"
    r"|sections?\s+modulus|natural frequency|factor of safety)\b",
    re.I,
)
_DESIGN_CONSTRAINT = re.compile(
    r"\b(?:compl(?:y|iance|iant)|conform\w*|in accordance with|according to|as per|per\b|to the requirements of"
    r"|design life|service life|exposure class|support conditions?|load combinations?|safety factors?"
    r"|material|grade|code|standard|specification|assum\w+|use\b|adopt\w*)\b",
    re.I,
)
_DOCUMENTATION = re.compile(
    r"\b(?:document\w*|describe|explain|justif\w+|assumptions?|summari[sz]e|cite|citations?"
    r"|references?|record|rationale|methodology|method statement|revision|sign-?off|notes?"
    r"|comments?|discuss\w*|state)\b",
    re.I,
)
_HEADING_WORDS = re.compile(
    r"\b(?:section|heading|chapter|titled|title|table of contents|summary|executive summary|introduction"
    r"|conclusions?|appendix|appendices|abstract|assumptions|references|bill of materials|schedule"
    r"|title block|revision|overview|scope|recommendations|results|methodology|background|table|figure|diagram|drawing)\b",
    re.I,
)
_STOP = frozenset(
    "a an the and or but if then of for to in on at by with without from into onto as is are was were be been "
    "being this that these those it its their there here which who whom whose what when where why how not no "
    "nor so than too very can could would should shall will must may might do does did done have has had "
    "each every all any some such own same other another more most much many few less least both either "
    "neither per via about above below under over between among through during before after again further "
    "once only also just you your we our us i me my he she him her they them themselves yourself".split()
)
_GENERIC = frozenset(
    "report document file files output outputs input inputs deliverable deliverables section sections "
    "item items part parts detail details information data result results task work project following "
    "required requirement requirements need needed please make sure ensure given using use used based "
    "within including include includes included contain contains containing provide provided "
    "package ideally preferably optionally also possible check checks keep state calculation calculations".split()
)
_TERM_VERBS = (
    "include|provide|produce|create|prepare|write|generate|calculate|compute|determine|evaluate|estimate"
    "|derive|verify|confirm|ensure|describe|explain|justify|submit|deliver|save|export|draw|develop|select"
    "|specify|identify|assess|analy[sz]e|review|compare|tabulate|annotate|cite|follow|comply|apply|adopt"
    "|assume|compile|update|revise|convert|attach|add|demonstrate|define|perform|conduct|obtain|recommend"
    "|propose|keep|maintain|limit|restrict|stay|remain"
)
_VERB_RE = re.compile(r"^(?:" + _TERM_VERBS + r")$", re.I)
_WORD = re.compile(r"[A-Za-z][A-Za-z\-]{2,}")
_ABBREV = frozenset(
    "e.g. i.e. fig. figs. eq. eqs. no. approx. vs. etc. sec. cf. ref. max. min. dr. inc. st.".split()
)
_BULLET = re.compile(r"^\s*(?:[-*•●▪]|\d{1,3}[.)]|\(?[a-zA-Z]\)|\([ivx]{1,4}\))\s+")


def stem(word: str) -> str:
  """A small suffix stemmer: enough to match plurals and -ing/-ed forms."""
  w = word.lower()
  if len(w) > 5 and w.endswith("ing"):
    return w[:-3]
  if len(w) > 4 and w.endswith("ies"):
    return w[:-3] + "y"
  if len(w) > 4 and w.endswith("ed"):
    return w[:-2]
  if len(w) > 4 and w.endswith("es"):
    return w[:-2]
  if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
    return w[:-1]
  return w


# --- Segmentation -------------------------------------------------------------


@dataclasses.dataclass
class _Stmt:
  start: int
  end: int
  text: str
  lead: str  # the lead-in sentence of a bullet list ("The report must contain")


def _sentences(body: str, base: int) -> list[tuple[int, int, str]]:
  out, last = [], 0
  for m in re.finditer(r"(?<=[.!?])\s+(?=[A-Z\"“(\[])|;\s+", body):
    words = body[last : m.start()].split()
    if m.group().strip() == "" and words and words[-1].lower() in _ABBREV:
      continue
    out.append((last, m.start()))
    last = m.end()
  out.append((last, len(body)))
  return [(base + a, base + b, body[a:b].strip()) for a, b in out if body[a:b].strip()]


def _statements(text: str) -> list[_Stmt]:
  """Splits an instruction into statements, keeping the lead-in of bullet lists."""
  stmts: list[_Stmt] = []
  lead, pos = "", 0
  for line in text.splitlines(keepends=True):
    raw = line.rstrip("\r\n")
    start, pos = pos, pos + len(line)
    if not raw.strip():
      lead = ""
      continue
    m = _BULLET.match(raw)
    offset = m.end() if m else len(raw) - len(raw.lstrip())
    body = raw[offset:].rstrip()
    if not m:
      if body.endswith(":"):
        lead = body[:-1]
        continue
      lead = ""
    for s, e, t in _sentences(body, start + offset):
      stmts.append(_Stmt(s, e, t, lead if m else ""))
  return stmts


# --- Clause analysis ----------------------------------------------------------


def _strip_examples(text: str) -> tuple[str, list[str]]:
  examples: list[str] = []
  for m in _EXAMPLE_PAREN.finditer(text):
    examples.append(m.group()[1:-1].strip())
  text = _EXAMPLE_PAREN.sub(" ", text)
  m = _EXAMPLE_TAIL.search(text)
  if m:
    examples.append(m.group(1).strip())
    text = text[: m.start()]
  return re.sub(r"\s+", " ", text).strip(" ,;:"), examples


def _split_clauses(text: str) -> list[str]:
  """Splits "do A and then write B" into clauses that each start with a verb."""
  pattern = re.compile(
      r"\s*,?\s+(?:and then|and also|and|then|as well as)\s+(?=(?:" + _VERBS + r")\b)", re.I
  )
  parts, last = [], 0
  for m in pattern.finditer(text):
    parts.append(text[last : m.start()])
    last = m.end()
  parts.append(text[last:])
  return [p.strip(" ,;") for p in parts if p.strip(" ,;")]


def _items(tail: str) -> list[str]:
  """Splits an enumeration into its items, or returns [] if it is not one."""
  if re.search(r"\bor\b", tail, re.I):
    return []
  parts = re.split(r",\s*(?:and\s+)?|\s+and\s+|\s*&\s*|\s*;\s*", tail)
  parts = [re.sub(r"^(?:a|an|the|some)\s+", "", p.strip(" .:"), flags=re.I) for p in parts]
  parts = [p for p in parts if p]
  if len(parts) < 2 or any(len(p.split()) > MAX_ITEM_WORDS for p in parts):
    return []
  return parts


def _condition(text: str) -> tuple[str, Condition | None]:
  m = _CONDITION_LEAD.match(text)
  if m:
    main, kind, cond = m.group("main"), m.group("kind").lower(), m.group("cond").strip()
  else:
    m = _CONDITION_TAIL.match(text)
    if not m or _QUESTION_VERBS.search(m.group("main")):
      return text, None
    main, kind, cond = m.group("main"), m.group("kind").lower(), m.group("cond").strip()
  if not cond or not main.strip():
    return text, None
  return main.strip(), Condition(kind, cond, _key_terms(cond)[0], negated=kind == "unless")


def _normalise_units(units: list[str]) -> list[str]:
  seen: dict[str, None] = {}
  for u in units:
    seen[u] = None
  return list(seen)


def _key_terms(text: str) -> tuple[list[str], list[str]]:
  """Returns `(terms, phrases)`: up to MAX_TERMS key words, and quoted phrases."""
  phrases = [
      m.group(1).strip()
      for m in re.finditer(r"[\"“«`]([^\"”»`\n]{2,80})[\"”»`]", text)
      if "/" not in m.group(1) and not verification.extract_paths(m.group(1), "/")
  ]
  text = re.sub(r"[\"“«`][^\"”»`\n]{2,80}[\"”»`]", " ", text)
  terms: list[str] = [m.group().strip().lower() for m in _STANDARD.finditer(text)]
  text = _STANDARD.sub(" ", text)
  text = re.sub(r"\S*/\S*\.\w{1,5}\b", " ", text)  # paths
  # an object phrase after "section on ..." / "table of ..." / "calculation of ..." is best
  m = re.search(
      r"\b(?:section|chapter|heading|table|figure|diagram|drawing|chart|appendix|summary|calculations?"
      r"|checks?|analysis|verification|assessment|list|schedule)\s+(?:of|on|for|showing|covering|describing)\s+(.+)$",
      text, re.I)
  if m:
    text = m.group(1)
  words: list[str] = []
  for w in _WORD.findall(text):
    lw = w.lower().strip("-")
    if len(lw) < 3 or lw in _STOP or lw in _GENERIC or _VERB_RE.match(lw):
      continue
    for part in lw.split("-"):
      if len(part) >= 3 and part not in _STOP and part not in _GENERIC and part not in words:
        words.append(part)
  ranked = sorted(range(len(words)), key=lambda i: (-len(words[i]), i))[: max(MAX_TERMS - len(terms), 0)]
  terms += [words[i] for i in sorted(ranked)]
  return terms[:MAX_TERMS], phrases


def _units_in(text: str) -> list[str]:
  return _normalise_units(_UNIT_AFTER_NUMBER.findall(text) + _UNIT_AFTER_IN.findall(text))


def _classify(text: str, parent: str = "") -> tuple[str, str]:
  """Returns `(category, expected_evidence)` for a clause."""
  text = re.sub(r"\bcalculations?\s+(?:package|report|document|pack|sheet|file|memo|note)s?\b", " ", text, flags=re.I)
  both = f"{parent} {text}"
  has_number = bool(_NUMBER.search(text))
  standard = bool(_STANDARD.search(both))
  if has_number and _CONSTRAINT.search(text):
    return "numerical_constraint", "numeric_value"
  if _CALC.search(text) or (_QUANTITIES.search(text) and re.search(r"\b(?:calculations?|checks?)\b", text, re.I)):
    return "engineering_calculation", "numeric_value"
  if standard or _DESIGN_CONSTRAINT.search(text):
    return "design_constraint", "reference" if standard else "text"
  if _DOCUMENTATION.search(text):
    return "documentation", "reference" if re.search(r"\b(?:cite|references?|citations?)\b", text, re.I) else "text"
  evidence = "heading" if _HEADING_WORDS.search(both) else "text"
  return "required_content", evidence


def _ambiguities(text: str, terms: list[str], phrases: list[str], category: str) -> list[dict[str, str]]:
  found = []
  for code, pattern in _AMBIGUOUS:
    m = pattern.search(text)
    if m:
      found.append({"code": code, "text": m.group().strip()[:40]})
  if category != "deliverable" and not terms and not phrases:
    found.append({"code": "no_identifiable_subject", "text": ""})
  return found


def _input_mention(text: str, path: str) -> bool:
  """True if `path` is mentioned as something to read, not something to produce."""
  base = posixpath.basename(path)
  i = text.find(base)
  if i < 0:
    return False
  before = text[max(0, i - 45) : i]
  before = re.sub(r"[\"“`'(/\s]*$", " ", before)  # drop the quote/dir prefix
  before = re.sub(r"\S*/\s*$", "", before)
  if _OUTPUT_CUE.search(before) and not re.search(r"\bfrom\s*\S*\s*$", before, re.I):
    return False
  return bool(_INPUT_CUE.search(before))


# --- Extraction ---------------------------------------------------------------


class _Builder:
  def __init__(self, workdir: str):
    self.workdir = workdir
    self.items: list[Requirement] = []
    self.ignored = 0
    self.group_no = 0

  def add(self, **fields: Any) -> Requirement:
    req = Requirement(id="", **fields)
    self.items.append(req)
    return req

  def new_group(self) -> str:
    self.group_no += 1
    return f"A{self.group_no}"


def _modality(text: str, lead: str) -> tuple[str, str, str] | None:
  """Returns `(origin, strength, polarity)`, or `None` if the text is no directive."""
  whole = f"{lead} {text}"
  if _NOT_REQUIRED.search(whole):
    return "explicit", "required", "not_required"
  m = verification.NEGATION.search(whole)
  if m and m.start() <= 30 + len(lead):
    return "explicit", "required", "prohibited"
  if _MANDATORY.search(whole) or (lead and _LEAD_REQUIRED.search(lead)):
    return "explicit", "required", "required"
  if _RECOMMENDED.search(whole):
    return "explicit", "recommended", "required"
  if _IMPERATIVE.match(text):
    return "explicit", "required", "required"
  if _DESCRIPTIVE_DELIVERABLE.search(whole):
    return "inferred", "required", "required"
  return None


def _analyse_clause(b: _Builder, clause: str, lead: str, start: int, end: int, quote: str) -> None:
  clean, examples = _strip_examples(clause)
  if not clean:
    b.ignored += 1
    return
  mod = _modality(clean, lead)
  # a negation later in the clause negates only its tail: "write X without using Y"
  tail_negation = verification.NEGATION.search(clean)
  if mod and mod[2] == "required" and tail_negation and tail_negation.start() > 30:
    head, tail = clean[: tail_negation.start()].strip(" ,"), clean[tail_negation.start() :]
    _analyse_clause(b, head, lead, start, end, quote)
    b.add(
        description=tail, category=_classify(tail)[0], origin="explicit", polarity="prohibited",
        expected_evidence="unknown", confidence="medium", source=Source(start, end, quote),
    )
    return
  scan = f"{lead} {clean}"
  if mod and mod[2] != "required":  # V1 drops negated paths; V2 wants to know them
    scan = verification.NEGATION.sub(" ", _NOT_REQUIRED.sub(" ", scan))
  refs = verification.extract_refs(scan, b.workdir)
  refs = [r for r in refs if not _input_mention(clean, r.path)]
  if mod is None:
    if refs:  # a path is named without any directive: an inferred expectation
      mod = ("inferred", "required", "required")
    else:
      b.ignored += 1
      return
  origin, strength, polarity = mod
  source = Source(start, end, quote)
  main, condition = _condition(clean)
  designation = "conditional" if condition else "mandatory"
  group_prefix = b.new_group() if len({r.group for r in refs if r.group is not None}) else None
  paths: list[str] = []
  for ref in refs:
    paths.append(ref.path)
    b.add(
        description=(f"Deliver {ref.path}" if polarity == "required" else f"Do not deliver {ref.path}"),
        category="deliverable", designation=designation, origin=origin,
        strength=strength, polarity=polarity, expected_evidence="file", condition=condition,
        deliverable_path=ref.path, strong_path=ref.strong,
        alternative_group=f"{group_prefix}.{ref.group}" if ref.group is not None and group_prefix else None,
        confidence="high" if ref.strong and origin == "explicit" else "medium",
        ambiguities=[] if ref.strong else [{"code": "bare_filename", "text": ""}],
        source=source,
    )
  if polarity != "required":
    if not refs:
      b.add(
          description=main, category=_classify(main)[0], designation=designation, origin=origin,
          polarity=polarity, expected_evidence="unknown", condition=condition, confidence="medium",
          examples=examples, source=source,
      )
    return
  # the content a path-bearing clause asks for sits after "containing ...", etc.
  body = main
  for ref in refs:
    body = re.sub(r"\S*" + re.escape(posixpath.basename(ref.path)) + r"\S*", " ", body)
  trigger = _ENUM_TRIGGER.search(body)
  tail = body[trigger.end():] if trigger else ""
  while True:  # "containing sections: A, B" holds two triggers
    nested = _ENUM_TRIGGER.match(tail)
    if not nested:
      break
    tail = tail[nested.end():]
  items = _items(tail) if tail else []
  if not items and tail and re.search(r"\b(?:sections?|chapters?|headings?|titled)\b", body, re.I):
    one = re.sub(r"^(?:on|for|about|titled|called|named)\s+", "", tail.strip(" .:"), flags=re.I)
    if one and len(one.split()) <= MAX_ITEM_WORDS and not re.search(r"\bor\b", one, re.I):
      items = [one]  # "a section: Shear Check" names a single heading
  headings = bool(re.search(r"\b(?:sections?|chapters?|headings?|titled)\b", body, re.I)) and bool(items)
  if refs and not trigger:
    return  # a deliverable path alone: nothing more is asked
  pieces = items or [body if not refs else tail]
  for piece in pieces:
    piece = re.sub(r"\s+", " ", piece).strip(" ,;:.")
    if not piece or len(piece) < 3:
      continue
    category, evidence = ("required_content", "heading") if headings else _classify(piece, body)
    terms, phrases = _key_terms(piece)
    if not terms and not phrases:
      terms, phrases = _key_terms(body)
    amb = _ambiguities(piece, terms, phrases, category)
    any_mode = bool(re.search(r"\bor\b", piece, re.I) and not refs)
    if any_mode:
      amb.append({"code": "alternatives", "text": ""})
    explicit_strong = origin == "explicit" and strength == "required" and not amb
    b.add(
        description=piece, category=category, designation=designation, origin=origin, strength=strength,
        polarity=polarity, expected_evidence=evidence, condition=condition, applies_to=list(paths),
        terms=terms, phrases=phrases, units=_units_in(piece), term_mode="any" if any_mode else "all",
        ambiguities=amb, examples=examples,
        confidence="low" if amb or not (terms or phrases) else ("high" if explicit_strong and len(terms) >= 2 else "medium"),
        source=source,
    )


def extract_requirements(instruction: str, workdir: str) -> RequirementSet:
  """Extracts the requirements an instruction states.

  Args:
    instruction: The task instruction, verbatim.
    workdir: The task's working directory, for relative deliverable paths.

  Returns:
    A `RequirementSet`. It never raises on odd text; it may be empty.
  """
  b = _Builder(posixpath.normpath(workdir or "/"))
  for stmt in _statements(instruction or ""):
    if len(stmt.text) > 1200:  # a wall of text is one statement at most
      stmt = _Stmt(stmt.start, stmt.end, stmt.text[:1200], stmt.lead)
    clauses = _split_clauses(stmt.text)
    for clause in clauses:
      _analyse_clause(b, clause, stmt.lead, stmt.start, stmt.end, stmt.text[:200])
  items = b.items
  truncated = len(items) > MAX_REQUIREMENTS
  items = items[:MAX_REQUIREMENTS]
  for i, req in enumerate(items, 1):
    req.id = f"R{i:03d}"
  return RequirementSet(items, ignored_statements=b.ignored, truncated=truncated)
