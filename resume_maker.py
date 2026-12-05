#!/usr/bin/env python3
"""
Tailored resume maker for the job alert bot.

For a strong-match job it sends the job description, your candidate profile and your
resume rules to the Claude API, gets back the resume content as JSON, and builds a
.docx in the locked format (Georgia 16 bold name, Georgia 11 bold headers, Calibri 10
body; Summary, Technical Skills, Professional Experience, Education, Certifications).

Needs two GitHub secrets:
  ANTHROPIC_API_KEY  your Claude API key (console.anthropic.com)
  RESUME_PROFILE     your candidate profile text (contacts, roles, dates, real stories,
                     confirmed skills). Kept as a secret because this repo is public.
Optional:
  RESUME_RULES       your own resume rules. When set, they replace the built-in rules.

Test on your computer without email:
  python resume_maker.py job.json      (job.json has title, company, url, text)
"""
import json
import os
import re
import sys
from pathlib import Path
from urllib.request import Request, urlopen

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt

ROOT = Path(__file__).parent
OUT_DIR = ROOT / "resumes_out"

DEFAULT_RULES = """You tailor resumes for the candidate described in CANDIDATE PROFILE. Follow every rule.

ROUTING (pick one track from the job):
- DE track (data engineer, analytics engineer, ETL, platform, pipeline roles): name, email and
  phone from the profile's DE contact line. Pure DE header, no hybrid header.
- DA track (data analyst, BI, reporting, SQL analyst, W2/contract roles): DA contact line.
  Header "Data Analytics | Business Intelligence | Data Engineering".
- BA track (business analyst only): BA contact line, and the BA titles and dates in the profile.
If the posting title differs from the candidate's (BI Engineer, Analytics Engineer...), mirror
the posting's exact title in the summary's first words.

CONTENT:
- Sections: Professional Summary, Technical Skills, Professional Experience, Education, Certifications.
- Summary 3-4 sentences, no buzzwords, lead with years and core stack, pack in domain vocabulary.
- Technical Skills: 6-8 categories. Summary and Skills carry the ATS keyword push (target 88-97%).
  Pair acronym and full phrase once (e.g. Structured Query Language (SQL)). No duplicates or filler.
- Bullets: Capital One 6-7, Humana 5-6, Aditya Birla 4-5. Each bullet starts with a strong,
  specific action verb, follows one main JD responsibility, then tells a real engineering story
  (situation, what was built, what changed). About 2 lines. Never copy JD sentences.
  Name SQL and Python often. Do not repeat an opening verb within a role.
- No leveraged, spearheaded, utilized, "familiar with", "(Concepts)", hedging or "equivalent".
- Role voice: Capital One owns and fixes (senior); Humana discovers and delivers (mid);
  Aditya Birla learns and grows (junior: never "led"; supported/assisted/contributed are fine).
- Domain integrity, zero crossover: Capital One = financial services (transactions, CRM, PCI-DSS,
  risk/decisioning). Humana = healthcare payer (837, 834, NCPDP, PHI, HIPAA). Aditya Birla =
  Indian insurance (underwriting, fraud, IRDAI context; never US payer formats or HIPAA).
- Cloud per employer: one cloud per story. Humana GCP primary; Aditya Birla AWS primary;
  Capital One whichever the JD needs. A NoSQL store must match that employer's cloud.
- One primary tool per role for transformation, orchestration and warehouse unless the second has
  a clearly different job. Tech line under each role lists only tools its bullets discuss.
- Tool dates: Microsoft Fabric and LangGraph at Capital One only; Claude API, Snowpark, GitHub
  Copilot at Capital One or late Humana only. Never Informatica. No tool before it existed.
- Never claim behavior a platform does automatically; claim only the levers actually controlled.
- Metrics: one or two believable numbers per role, at least 5 total, only modest round figures.
  No suspiciously precise numbers.
- Use only skills in the profile. Preferred JD tools with no credible story go in Skills only.
  A required JD capability with no story: build it at the employer where it fits naturally and
  list it in "built_stories" so the candidate can prepare. A required skill the candidate does not
  have at all: do not claim it; list it in "gaps".
- Education: the M.S. only, one line. No bachelor's, no LinkedIn, no work authorization section,
  no location on role headers. Certifications: lead with the one matching the JD's main platform.
- Never use em dashes or en dashes anywhere. Use commas, colons or hyphens.
- If the posting says no sponsorship, US citizens only, or clearance required, put it in "flags".

"""

# The output format is fixed so the .docx builder can read it. Your own rules (secret
# RESUME_RULES) replace DEFAULT_RULES above; this part is always added after them.
OUTPUT_SPEC = """Whatever the rules above say: never use em dashes, run the knockout checks before
writing, and return ONLY a JSON object, no prose, no code fences. Your file is not seen by
anyone until the candidate reviews it, so put every flag in the lists below.
{
 "ats_match": 0-100 integer, your honest estimate of keyword match against the JD,
 "track": "DE" | "DA" | "BA",
 "name": "", "email": "", "phone": "", "location": "City, ST",
 "header": "tagline for line 3, or empty",
 "summary": "",
 "skills": [{"category": "", "items": ""}],
 "experience": [{"title": "", "company": "", "dates": "", "tech": [""], "bullets": [""]}],
 "education": ["one line per degree"],
 "certifications": [""],
 "knockouts": ["sponsorship, clearance, citizenship, onsite location, years, degree, PERM ad, scam signs"],
 "built_stories": ["built story to prep"],
 "metrics_to_confirm": ["new metric and where it is"],
 "gaps": ["JD requirement with no honest bridge"],
 "flags": ["anything else: location choice, pay, application system tips"]
}"""


def _call_claude(job, profile):
    cfg = json.loads((ROOT / "config.json").read_text()).get("resume", {})
    prompt = (f"CANDIDATE PROFILE:\n{profile}\n\n"
              f"JOB POSTING\nTitle: {job['title']}\nCompany: {job['company']}\n"
              f"Location: {job.get('location', '')} ({job.get('mode', '')})\n"
              f"Apply link: {job.get('url', '')}\nPay: {job.get('pay', '')}\n\n{job['text'][:24000]}")
    body = {
        "model": cfg.get("model", "claude-sonnet-5-5"),
        "max_tokens": int(cfg.get("max_tokens", 8000)),
        "system": (os.environ.get("RESUME_RULES") or DEFAULT_RULES) + "\n\n" + OUTPUT_SPEC,
        "messages": [{"role": "user", "content": prompt}],
    }
    req = Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                  headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                           "anthropic-version": "2023-06-01",
                           "content-type": "application/json"})
    with urlopen(req, timeout=240) as r:
        data = json.loads(r.read().decode())
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("Claude did not return JSON")
    return json.loads(m.group(0))


def _no_dashes(x):
    """Em/en dashes are banned on every resume."""
    if isinstance(x, str):
        x = re.sub(r"\s*—\s*", ", ", x)
        return x.replace("–", "-")
    if isinstance(x, list):
        return [_no_dashes(i) for i in x]
    if isinstance(x, dict):
        return {k: _no_dashes(v) for k, v in x.items()}
    return x


# ---------- docx ----------

def _font(run, name="Calibri", size=10, bold=False, italic=False):
    run.font.name = name
    run.font.size = Pt(size)
    run.bold = bold
    run.italic = italic
    run._element.rPr.rFonts.set(qn("w:eastAsia"), name)


def _para(doc, space_after=2):
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(space_after)
    p.paragraph_format.space_before = Pt(0)
    return p


def _header(doc, text):
    p = _para(doc, 3)
    p.paragraph_format.space_before = Pt(8)
    _font(p.add_run(text.upper()), "Georgia", 11, bold=True)
    border = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", "000000")):
        bottom.set(qn(k), v)
    border.append(bottom)
    p._p.get_or_add_pPr().append(border)


def build_docx(r, path):
    doc = Document()
    for s in doc.sections:
        s.top_margin = s.bottom_margin = Inches(0.6)
        s.left_margin = s.right_margin = Inches(0.7)
    width = doc.sections[0].page_width - doc.sections[0].left_margin - doc.sections[0].right_margin

    p = _para(doc, 2)
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _font(p.add_run(r["name"]), "Georgia", 16, bold=True)
    p = _para(doc, 2 if r.get("header") else 4)
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _font(p.add_run(" | ".join(x for x in (r.get("location"), r.get("phone"), r.get("email")) if x)))
    if r.get("header"):
        p = _para(doc, 4)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _font(p.add_run(r["header"]), bold=True)

    _header(doc, "Professional Summary")
    _font(_para(doc).add_run(r["summary"]))

    _header(doc, "Technical Skills")
    for s in r["skills"]:
        p = _para(doc, 1)
        _font(p.add_run(s["category"] + ": "), bold=True)
        _font(p.add_run(s["items"]))

    _header(doc, "Professional Experience")
    for e in r["experience"]:
        p = _para(doc, 1)
        p.paragraph_format.space_before = Pt(4)
        p.paragraph_format.tab_stops.add_tab_stop(width, WD_TAB_ALIGNMENT.RIGHT)
        _font(p.add_run(f"{e['title']} | {e['company']}"), bold=True)
        _font(p.add_run("\t" + e["dates"]), bold=True)
        if e.get("tech"):
            tp = _para(doc, 1)
            _font(tp.add_run(" \u00b7 ".join(e["tech"])), italic=True)
        for b in e["bullets"]:
            bp = doc.add_paragraph(style="List Bullet")
            bp.paragraph_format.space_after = Pt(1)
            _font(bp.add_run(b))

    _header(doc, "Education")
    edu = r["education"] if isinstance(r["education"], list) else [r["education"]]
    for line in edu:
        _font(_para(doc, 1).add_run(line))

    _header(doc, "Certifications")
    for c in r["certifications"]:
        bp = doc.add_paragraph(style="List Bullet")
        bp.paragraph_format.space_after = Pt(1)
        _font(bp.add_run(c))
    doc.save(path)


def _safe(s, n=40):
    s = re.sub(r"[^A-Za-z0-9 ._-]", " ", s or "")
    return "_".join(s.split())[:n]


def make_resume(job):
    """Return {'ats': int, 'path': Path, 'gaps': [...], 'built': [...], 'flags': [...]}."""
    profile = os.environ.get("RESUME_PROFILE") or (ROOT / "resume_profile.md").read_text()
    r = _no_dashes(_call_claude(job, profile))
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / (f"{_safe(r.get('name') or 'Resume', 20)}_{_safe(job['company'], 25)}_"
                      f"{_safe(job['title'], 40)}.docx")
    build_docx(r, path)
    return {"ats": int(r.get("ats_match") or 0), "path": path, "track": r.get("track", ""),
            "knockouts": r.get("knockouts") or [], "built": r.get("built_stories") or [],
            "metrics": r.get("metrics_to_confirm") or [], "gaps": r.get("gaps") or [],
            "flags": r.get("flags") or []}


if __name__ == "__main__":
    job = json.loads(Path(sys.argv[1]).read_text())
    res = make_resume(job)
    print(f"ATS match: ~{res['ats']}%\n{res['path']}")
    for k in ("knockouts", "built", "metrics", "gaps", "flags"):
        for x in res[k]:
            print(f"{k}: {x}")
