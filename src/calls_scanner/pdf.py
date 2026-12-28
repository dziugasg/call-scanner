"""PDF export of a project idea (fpdf2, pure Python).

A Unicode TrueType font is needed for Lithuanian and other non-Latin-1 characters. The first font found is used:
PDF_FONT / PDF_FONT_BOLD environment variables, DejaVu Sans (Linux, installed in the Docker image) or Arial (macOS).
Without one, text falls back to the built-in Helvetica with unsupported characters replaced.
"""

import os
from datetime import date
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from . import db, store

FONT_CANDIDATES = [
    (os.getenv("PDF_FONT", ""), os.getenv("PDF_FONT_BOLD", "")),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"),
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ("/Library/Fonts/Arial Unicode.ttf", "/Library/Fonts/Arial Unicode.ttf"),
]

INK = (16, 24, 40)
MUTED = (102, 112, 133)
ACCENT = (37, 87, 214)
LINE = (228, 231, 236)
BAND = {"good": (18, 183, 106), "ok": (247, 144, 9), "weak": (240, 68, 56), "none": (152, 162, 179)}
SEVERITY = {"high": (240, 68, 56), "medium": (247, 144, 9), "low": (18, 183, 106)}


def _band(v) -> str:
    return "none" if v is None else ("good" if v >= 75 else ("ok" if v >= 55 else "weak"))


class IdeaPDF(FPDF):
    def __init__(self):
        super().__init__(format="A4")
        self.set_margins(18, 16, 18)
        self.set_auto_page_break(True, margin=18)
        self.body_family = "Helvetica"
        self.unicode = False
        for regular, bold in FONT_CANDIDATES:
            if regular and Path(regular).is_file():
                self.add_font("Body", "", regular)
                self.add_font("Body", "B", bold if bold and Path(bold).is_file() else regular)
                self.body_family, self.unicode = "Body", True
                break
        self.footer_text = ""

    def multi_cell(self, *args, **kwargs):  # left-aligned by default (fpdf2 justifies, which spaces words oddly)
        kwargs.setdefault("align", "L")
        return super().multi_cell(*args, **kwargs)

    def t(self, text) -> str:
        text = str(text or "")
        if self.unicode:
            return text
        repl = {"–": "-", "—": "-", "’": "'", "‘": "'", "“": '"', "”": '"', "•": "-", "…": "...", "€": "EUR "}
        for a, b in repl.items():
            text = text.replace(a, b)
        return text.encode("latin-1", "replace").decode("latin-1")

    def font(self, size: float, bold: bool = False, color=INK):
        self.set_font(self.body_family, "B" if bold else "", size)
        self.set_text_color(*color)

    def footer(self):
        self.set_y(-12)
        self.font(7.5, color=MUTED)
        self.cell(0, 5, self.t(self.footer_text), align="L")
        self.cell(0, 5, f"{self.page_no()}/{{nb}}", align="R")

    # -- building blocks
    def para(self, text, size=10, color=INK, bold=False, gap=2.5, h=5):
        if not text:
            return
        self.font(size, bold, color)
        self.multi_cell(0, h, self.t(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.ln(gap)

    def heading(self, text, score=None, score_label=""):
        if self.get_y() > self.h - 40:
            self.add_page()
        self.ln(2)
        self.font(9, True, MUTED)
        self.cell(self.get_string_width(self.t(text.upper())) + 2, 6, self.t(text.upper()))
        if score is not None:
            col = BAND[_band(score)]
            label = self.t(f"{score_label}{score}/100")
            self.font(8, True, (255, 255, 255))
            w = self.get_string_width(label) + 4
            self.set_fill_color(*col)
            self.cell(w, 4.6, label, fill=True, align="C")
        self.ln(6.5)
        self.set_draw_color(*LINE)
        self.line(self.l_margin, self.get_y() - 0.8, self.w - self.r_margin, self.get_y() - 0.8)
        self.ln(1.5)

    def bullets(self, items, numbered=False, size=10):
        self.font(size)
        for n, it in enumerate(items, 1):
            mark = f"{n}." if numbered else ("•" if self.unicode else "-")
            self.set_x(self.l_margin)
            self.cell(6, 5, mark)
            self.multi_cell(0, 5, self.t(it), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            self.ln(0.8)
        self.ln(1.5)

    def meter(self, x, y, w, label, value, note):
        col = BAND[_band(value)]
        self.set_xy(x, y)
        self.font(8.5, True)
        self.cell(w - 12, 4.5, self.t(label))
        self.font(10, True, col)
        self.cell(12, 4.5, "–" if value is None else str(value), align="R")
        self.set_fill_color(233, 237, 242)
        self.rect(x, y + 5.6, w, 2.2, style="F")
        if value:
            self.set_fill_color(*col)
            self.rect(x, y + 5.6, w * value / 100, 2.2, style="F")
        self.set_xy(x, y + 9)
        self.font(7.5, color=MUTED)
        self.multi_cell(w, 3.6, self.t(note or ""), new_x=XPos.LEFT, new_y=YPos.NEXT)
        return self.get_y()  # bottom of this meter


def idea_pdf(conn, idea_id: int) -> bytes | None:
    i = conn.execute(
        f"""SELECT i.*, c.title AS call_title, c.programme, c.deadline, c.opening_date, c.budget_text,
             c.funding_per_project, c.url AS call_url, c.external_id, {store.SOURCE_NAMES} AS source_name
           FROM project_ideas i JOIN calls c ON c.id = i.call_id JOIN sources s ON s.id = c.source_id WHERE i.id = ?""",
        (idea_id,)).fetchone()
    if not i:
        return None
    review = db.loads(i["review"], {}) or {}
    notes = review.get("notes", {}) or {}
    pub_ids = db.loads(i["publication_ids"], [])
    pubs = conn.execute(
        f"SELECT * FROM publications WHERE id IN ({','.join('?' * len(pub_ids))})", pub_ids).fetchall() if pub_ids else []
    pubs = sorted(pubs, key=lambda p: pub_ids.index(p["id"]))

    pdf = IdeaPDF()
    pdf.footer_text = f"Project idea drafted with AI by Calls Scanner · exported {date.today():%d %b %Y} · verify call rules before applying"
    pdf.alias_nb_pages()
    pdf.add_page()

    # title block
    pdf.font(8.5, True, ACCENT)
    pdf.cell(0, 5, pdf.t("PROJECT IDEA" + (f"  ·  {i['acronym']}" if i["acronym"] else "")), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.para(i["title"], size=16, bold=True, h=7, gap=1.5)
    pdf.para(f"for: {i['call_title']}", size=10, color=MUTED, gap=3)

    # key facts row
    facts = [
        ("Deadline", f"{i['deadline']}" if i["deadline"] else "open / rolling"),
        ("Funding per project", i["funding_per_project"] or (f"{i['budget_text']} total" if i["budget_text"] else "–")),
        ("Programme", i["programme"] or "–"),
        ("Source", i["source_name"]),
    ]
    col_w = (pdf.w - pdf.l_margin - pdf.r_margin) / 4
    y0 = pdf.get_y()
    pdf.set_fill_color(248, 249, 251)
    pdf.rect(pdf.l_margin, y0, col_w * 4, 15, style="F")
    for n, (label, value) in enumerate(facts):
        x = pdf.l_margin + n * col_w + 3
        pdf.set_xy(x, y0 + 2)
        pdf.font(7, True, MUTED)
        pdf.cell(col_w - 6, 3.5, pdf.t(label.upper()))
        pdf.set_xy(x, y0 + 6.2)
        pdf.font(8.5, True)
        pdf.multi_cell(col_w - 6, 3.8, pdf.t(str(value))[:80], new_x=XPos.RIGHT, new_y=YPos.TOP, max_line_height=3.8)
    pdf.set_y(y0 + 19)

    # scores
    score = i["fit_score"]
    yb = pdf.get_y()
    pdf.set_fill_color(*BAND[_band(score)])
    pdf.rect(pdf.l_margin, yb, 26, 22, style="F")
    pdf.set_xy(pdf.l_margin, yb + 3)
    pdf.font(20, True, (255, 255, 255))
    pdf.cell(26, 9, "–" if score is None else str(score), align="C")
    pdf.set_xy(pdf.l_margin, yb + 13)
    pdf.font(7, True, (255, 255, 255))
    pdf.cell(26, 4, "OVERALL FIT", align="C")
    mx = pdf.l_margin + 32
    mw = (pdf.w - pdf.r_margin - mx - 8) / 3
    ends = []
    for n, (label, val, note) in enumerate([("Call fit", i["score_call"], notes.get("call")),
                                            ("Team expertise", i["score_team"], notes.get("team")),
                                            ("Readiness (gaps)", i["score_ready"], notes.get("ready"))]):
        ends.append(pdf.meter(mx + n * (mw + 4), yb, mw, label, val, note))
    pdf.set_y(max([yb + 24, *ends]) + 3)
    pdf.para("Overall fit = 40% call fit + 35% team expertise + 25% readiness (assessed by a strict AI reviewer).",
             size=7.5, color=MUTED, gap=2)

    if review.get("verdict"):
        pdf.set_draw_color(*ACCENT)
        pdf.set_line_width(0.8)
        y = pdf.get_y()
        pdf.set_x(pdf.l_margin + 3)
        pdf.font(10, True)
        pdf.multi_cell(0, 5, pdf.t(review["verdict"]), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.line(pdf.l_margin, y, pdf.l_margin, pdf.get_y())
        pdf.set_line_width(0.2)
        pdf.ln(3)

    pdf.heading("Summary")
    pdf.para(i["summary"])

    team = db.loads(i["team"], [])
    if team:
        pdf.heading("Team")
        for t in team:
            pdf.font(10, True)
            pdf.cell(pdf.get_string_width(pdf.t(t.get("name"))) + 2, 5, pdf.t(t.get("name")))
            pdf.font(10, color=MUTED)
            pdf.multi_cell(0, 5, pdf.t("— " + (t.get("role") or "")), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(1)
        pdf.ln(1)

    consortium = db.loads(i["consortium"], [])
    if consortium:
        pdf.heading("Proposed consortium (known partners)")
        for m in consortium:
            prow = conn.execute("SELECT * FROM partners WHERE id = ?", (m.get("partner_id"),)).fetchone() if m.get("partner_id") else None
            label = (prow["name"] + (f" ({prow['short_name']})" if prow["short_name"] else "")) if prow else m.get("name")
            extra = ", ".join(x for x in ((prow["country"] if prow else None),) if x)
            pdf.font(10, True)
            pdf.cell(pdf.get_string_width(pdf.t(label)) + 2, 5, pdf.t(label))
            pdf.font(10, color=MUTED)
            pdf.multi_cell(0, 5, pdf.t((f"[{extra}] " if extra else "") + "— " + (m.get("role") or "")),
                           new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(1)
        pdf.ln(1)

    pdf.heading("Objectives")
    pdf.bullets(db.loads(i["objectives"], []), numbered=True)
    pdf.heading("Work packages")
    pdf.bullets(db.loads(i["work_packages"], []))
    pdf.heading("Fit with the call", i["score_call"])
    pdf.para(i["call_alignment"])
    if notes.get("call"):
        pdf.para(notes["call"], size=9, color=MUTED)
    pdf.heading("Expected impact")
    pdf.para(i["impact"])

    pdf.heading("Gaps & partners to find", i["score_ready"], "readiness ")
    for g in review.get("gaps", []):
        col = SEVERITY.get(g.get("severity"), MUTED)
        pdf.font(7, True, (255, 255, 255))
        pdf.set_fill_color(*col)
        label = pdf.t((g.get("severity") or "").upper())
        pdf.cell(15, 4.6, label, fill=True, align="C")
        pdf.font(8.5, color=MUTED)
        pdf.cell(20, 4.6, pdf.t(f" {g.get('kind') or ''}"))
        pdf.font(10)
        text = g.get("text") or ""
        if g.get("covered_by"):
            text += f"  → known partner: {g['covered_by']}"
        pdf.multi_cell(0, 4.8, pdf.t(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(1.2)
    if i["gaps"]:
        pdf.ln(1)
        pdf.para(i["gaps"], size=9, color=MUTED)

    if pubs:
        pdf.heading("Supporting publications", i["score_team"], "team expertise ")
        for n, p in enumerate(pubs, 1):
            pdf.font(9.5, True)
            pdf.set_x(pdf.l_margin)
            pdf.cell(6, 4.8, f"{n}.")
            pdf.multi_cell(0, 4.8, pdf.t(p["title"]), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            meta = " · ".join(x for x in (p["pub_date"], p["venue"], p["url"]) if x)
            pdf.set_x(pdf.l_margin + 6)
            pdf.font(8, color=MUTED)
            pdf.multi_cell(0, 4, pdf.t(meta), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(1.2)

    pdf.heading("Call")
    pdf.para(i["call_title"], size=9.5, bold=True, gap=1)
    pdf.para(" · ".join(x for x in (i["programme"], i["external_id"], f"opens {i['opening_date']}" if i["opening_date"] else None,
                                    f"deadline {i['deadline']}" if i["deadline"] else None) if x), size=8.5, color=MUTED, gap=1)
    if i["call_url"]:
        pdf.font(8.5, color=ACCENT)
        pdf.multi_cell(0, 4.5, pdf.t(i["call_url"]), link=i["call_url"], new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    return bytes(pdf.output())
