"""Key funding terms of each call, shown as columns in the calls list.

Budget per project, funding rate for a Lithuanian SME, and whether a research or higher-education institution
(MSI, "mokslo ir studijų institucija") must take part. Gemini reads them from the text already collected; EU calls
also get the standard rate of their action type, because topic pages only refer to the programme's general rules.
"""

import json
import logging
from concurrent.futures import ThreadPoolExecutor

from . import store
from .clients import ApiError, gemini_json
from .db import dumps, loads, today

log = logging.getLogger(__name__)
VERSION = 2  # raise to re-read every call after changing the prompt
BATCH = 8
TEXT_LIMIT = 4500

# Programme-wide rules. (action type prefix, rate for companies in %, MSI needed, explanation)
STANDARD = [
    ("HORIZON-RIA", 100, "no", "Horizon Europe Research and Innovation Action: 100% for all participants"),
    ("HORIZON-IA", 70, "no", "Horizon Europe Innovation Action: 70% for companies, 100% for non-profits"),
    ("EURATOM-IA", 70, "no", "Euratom Innovation Action: 70% for companies, 100% for non-profits"),
    ("HORIZON-CSA", 100, "no", "Horizon Europe Coordination and Support Action: 100% for all participants"),
    ("HORIZON-EIC-ACC", 70, "no", "EIC Accelerator: grant part covers up to 70%"),
    ("DIGITAL-JU-SIMPLE", 50, "no", "Digital Europe simple grant: 50%"),
    ("DIGITAL-JU-SME", 75, "no", "Digital Europe SME support action: 75% for SMEs, 50% for others"),
    ("DIGITAL-SIMPLE", 50, "no", "Digital Europe simple grant: 50%"),
    ("DIGITAL-SME", 75, "no", "Digital Europe SME support action: 75% for SMEs, 50% for others"),
    ("DIGITAL-CSA", 100, "no", "Digital Europe Coordination and Support Action: 100%"),
]

PROMPT = """You read funding calls for a Lithuanian small or medium-sized company (SME). For every call return its key terms.
Use only what the text says or what the line "Standard rule" says; a different rule in the text wins. Never guess: use
null / "unknown" when it is not stated.

1. Budget per project, in EUR (convert only if the text gives EUR; otherwise null):
   - project_min_eur / project_max_eur: smallest and largest funding ONE project can get. Only a maximum -> min null.
     A single fixed or expected amount -> both the same.
   - NEVER use the budget of the whole call, unless the text says that exactly one project is funded.
   - project_basis: "lithuanian_part" if the amount is only for the Lithuanian participants of an international project
     (prefer this amount when national limits differ by country); "participant" if it is per organisation, not per
     project; otherwise "project".
2. Funding rate (intensity) for an SME registered in Lithuania, in % of eligible costs:
   - sme_status: "rate" if stated; "not_eligible" if companies cannot receive funding in this call (e.g. only
     universities, municipalities, individuals, named organisations); "unknown" otherwise.
   - sme_rate_min / sme_rate_max: lowest and highest rate a micro, small or medium company can get for the main project
     activities, bonuses included. One rate -> both the same. Ignore the rates of large companies and other countries,
     and of side activities (patenting, certification, market preparation, consultancy, training).
     If rates differ by country and the Lithuanian one is not given -> "unknown", never the range across countries.
3. msi_required: must a research or higher-education institution (Lithuanian "mokslo ir studijų institucija", MSI:
   university, college, research institute) take part, as applicant or partner?
   - "yes": a project cannot be funded without one (including calls where only such institutions, their researchers or
     their students may apply).
   - "or_similar": the applicant must be a research institution OR another public institution of a fixed list (hospital,
     museum, library, archive...), so a company cannot apply without such an institution.
   - "no": the eligible applicants and consortium rules allow a project without any such institution, e.g. a company alone
     or companies together.
   - "unknown": the text does not say who can apply.
   For international calls with rules for the Lithuanian applicant, those rules decide.
Notes: one short English sentence each (max 160 characters) with the rule behind the value; empty if unknown.

{items}
"""

_S = {"type": "STRING"}
_N = {"type": "NUMBER", "nullable": True}
SCHEMA = {
    "type": "OBJECT",
    "properties": {"items": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {
            "id": {"type": "INTEGER"},
            "project_min_eur": _N, "project_max_eur": _N,
            "project_basis": {"type": "STRING", "enum": ["project", "lithuanian_part", "participant"]},
            "project_note": _S,
            "sme_status": {"type": "STRING", "enum": ["rate", "not_eligible", "unknown"]},
            "sme_rate_min": _N, "sme_rate_max": _N, "sme_note": _S,
            "msi_required": {"type": "STRING", "enum": ["yes", "or_similar", "no", "unknown"]}, "msi_note": _S,
        },
        "required": ["id", "project_basis", "sme_status", "msi_required", "project_note", "sme_note", "msi_note"],
    }}},
    "required": ["items"],
}


def standard_rule(action_type: str | None) -> tuple | None:
    return next((r for r in STANDARD if (action_type or "").startswith(r[0])), None)


def call_text(c) -> str:
    extra = loads(c["extra"], {}) or {}
    rule = standard_rule(extra.get("action_type"))
    parts = [
        ("Title", c["title"]), ("Programme", c["programme"]), ("Action type", extra.get("action_type")),
        ("Standard rule", rule and f"{rule[3]}. Any legal entities may form the consortium; no research institution is required."),
        ("Whole call budget", c["budget_text"]), ("Funding per project", c["funding_per_project"]),
        ("Eligibility and conditions", (c["eligibility"] or "")[:TEXT_LIMIT]),
        ("Description", (c["description"] or c["summary"] or "")[:1800]),
    ]
    return "\n".join(f"{k}: {v}" for k, v in parts if v)


def update(conn, source_id: int | None = None) -> int:
    """Read the terms of active calls that are new or whose text changed. Returns how many were updated."""
    conn.commit()
    rows = conn.execute(
        f"""SELECT * FROM calls WHERE removed_from_source = 0 AND COALESCE(status, '') != 'closed'
            AND (deadline IS NULL OR deadline >= ?) {'AND source_id = ?' if source_id else ''}""",
        (today(), *([source_id] if source_id else []))).fetchall()
    todo = []
    for c in rows:
        text = call_text(c)
        digest = store.text_hash(f"{VERSION}|{text}")
        if digest != c["terms_hash"]:
            todo.append((c["id"], text, digest, standard_rule((loads(c["extra"], {}) or {}).get("action_type"))))
    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]

    def read(batch):
        try:
            items = "\n\n".join(f"=== id={i} ===\n{text}" for i, text, _, _ in batch)
            return {r.get("id"): r for r in gemini_json(PROMPT.format(items=items), SCHEMA).get("items", [])}
        except (ApiError, ValueError) as e:
            log.warning("Reading funding terms failed: %s", e)
            return {}

    done = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for batch, found in zip(batches, pool.map(read, batches)):
            for cid, _, digest, rule in batch:
                if cid in found:
                    conn.execute("UPDATE calls SET terms = ?, terms_hash = ? WHERE id = ?",
                                 (dumps(clean(found[cid], rule)), digest, cid))
                    done += 1
            conn.commit()
    return done


def clean(r: dict, rule: tuple | None = None) -> dict:
    """Drop impossible values and fall back to the programme's standard rule."""
    out = {}
    lo, hi = _amount(r.get("project_min_eur")), _amount(r.get("project_max_eur"))
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    if lo or hi:
        out.update(project_min=lo, project_max=hi, project_basis=r.get("project_basis") or "project",
                   project_note=_note(r.get("project_note")))
    rates = [float(v) for v in (r.get("sme_rate_min"), r.get("sme_rate_max")) if v and 0 < float(v) <= 100]
    if r.get("sme_status") == "not_eligible":
        out.update(sme="not_eligible", sme_note=_note(r.get("sme_note")))
    elif rates:
        out.update(sme="rate", sme_min=min(rates), sme_max=max(rates), sme_note=_note(r.get("sme_note")))
    elif rule:
        out.update(sme="rate", sme_min=rule[1], sme_max=rule[1], sme_note=rule[3])
    msi = r.get("msi_required")
    if msi in ("yes", "or_similar", "no"):
        out.update(msi=msi, msi_note=_note(r.get("msi_note")))
    elif rule:
        out.update(msi=rule[2], msi_note="No research institution required by the programme's standard rules")
    return out


def _amount(value) -> float | None:
    return float(value) if value and float(value) > 0 else None


def _note(text) -> str:
    return " ".join(str(text or "").split())[:220]


def load(call) -> dict:
    try:
        return json.loads(call["terms"]) if call["terms"] else {}
    except (ValueError, KeyError, IndexError):
        return {}
