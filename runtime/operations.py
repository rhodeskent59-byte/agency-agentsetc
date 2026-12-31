"""Allowlisted, offline tools. Inputs are data, never commands."""
from collections import Counter
import json

SALES_FIELDS=("offer","scope","deliverable","authorization")
QUESTIONS={
    "offer":"What service are you asking about?",
    "scope":"What property or equipment is in scope?",
    "deliverable":"What deliverable do you need?",
    "authorization":"Who can authorize sharing the records?"
}

def field(value):
    if not isinstance(value,str) or not 1<=len(value.strip())<=160 or not value.isprintable():
        raise ValueError("Expected short printable text")
    return value.strip()

def string_list(value):
    if not isinstance(value,list) or len(value)>30:
        raise ValueError("Expected at most 30 short evidence labels")
    return [field(x) for x in value]

def execute(role, raw):
    data=json.loads(raw)
    if not isinstance(data,dict):
        raise ValueError("Expected a JSON object")
    if role=="sales-draft":
        if set(data)-set(SALES_FIELDS):
            raise ValueError("Unexpected intake field")
        facts={k:field(data[k]) for k in SALES_FIELDS if k in data}
        missing=[k for k in SALES_FIELDS if k not in facts]
        lines=["Thanks for your inquiry."]
        if "offer" in facts: lines.append("Service requested: "+facts["offer"]+".")
        if "scope" in facts: lines.append("Scope supplied: "+facts["scope"]+".")
        if "deliverable" in facts: lines.append("Requested deliverable: "+facts["deliverable"]+".")
        lines.extend(QUESTIONS[k] for k in missing)
        return {"tool":"sales-intake","draft":" ".join(lines),"supplied":list(facts),
                "missing":missing,"sent":False,"requires_human_review":True}
    if role=="evidence-review" and set(data)=={"required","observed"}:
        expected=string_list(data["required"])
        seen=Counter(string_list(data["observed"]))
        universe=set(expected)
        if not expected or len(universe)!=len(expected):
            raise ValueError("Use one to thirty distinct required labels")
        return {"tool":"evidence-check","found":[k for k in expected if k in seen],
                "missing":[k for k in expected if k not in seen],
                "duplicates":sorted(k for k,n in seen.items() if n>1),
                "unexpected":sorted(set(seen)-universe),"certified":False}
    raise ValueError("Unsupported tool or evidence fields")
