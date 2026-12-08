"""Rehearse the approval queue and both tools on fixed synthetic fixtures."""
import argparse
from datetime import date, datetime
import json
import os
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo
from runtime.worker import Queue, run_once, packed

FIXTURES=(
    ("intake","sales-draft",{"offer":"Equipment records","scope":"One fictional site"}),
    ("evidence","evidence-review",{"required":["location","photo","serial"],"observed":["photo","photo","serial"]})
)

def run(db, day):
    q=Queue(db)
    checks=[]
    for short, role, data in FIXTURES:
        job_id=f"routine-{day.isoformat()}-{short}"
        job=q.submit(job_id,role,packed(data),"offline","")
        if job["state"]=="pending":
            q.review(job_id,job["digest"],True)
        if q.read(job_id)["state"]=="approved":
            run_once(q,"offline","",5,job_id=job_id)
        row=q.read(job_id)
        events=[x["event"] for x in q.audit(job_id)]
        try:
            out=json.loads(row["output"] or "{}")
        except ValueError:
            out={}
        if short=="intake":
            valid=(out.get("tool")=="sales-intake" and out.get("missing")==["deliverable","authorization"]
                   and out.get("sent") is False)
        else:
            valid=(out.get("tool")=="evidence-check" and out.get("missing")==["location"]
                   and out.get("duplicates")==["photo"] and out.get("certified") is False)
        passed=row["state"]=="done" and valid and events==["submitted","approved","claimed","done"]
        checks.append({"id":job_id,"tool":out.get("tool"),"audit":events,"passed":passed})
    return {"date":day.isoformat(),"status":"pass" if all(x["passed"] for x in checks) else "fail",
            "checks":checks,"external_calls":0,"fixture":"synthetic"}

def main():
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,help="Optional dedicated routine database; never use a live queue")
    a=p.parse_args()
    today=datetime.now(ZoneInfo("America/Denver")).date()
    with tempfile.TemporaryDirectory() as directory:
        result=run(a.db or Path(directory)/"check.sqlite",today)
    print(json.dumps(result,indent=2))
    return 0 if result["status"]=="pass" else 1

if __name__=="__main__":
    raise SystemExit(main())
