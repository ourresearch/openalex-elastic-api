"""Copy the clinical-trials schema contract into this repo (oxjob #3262).

The schema is owned upstream (its `contract/fields.json`, one row per field: path, type, filter/sort/group_by/search
flags, which build step fills it). clinical_trials/fields.py and schemas.py are built from the copy at
clinical_trials/contract.json when the app boots, so a schema change is a re-run of this script, not a rewrite.

    PYTHONPATH=. venv/bin/python scripts/sync_clinical_trials_contract.py [path/to/fields.json] [--check]

Keeps only what the API reads (fields, virtual, works_side, registry_keys, generated, contract_version). --check exits 1 when the copy is stale.
"""
import datetime
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET = os.path.join(HERE, "clinical_trials", "contract.json")
VOCAB_TARGET = os.path.join(os.path.dirname(TARGET), "vocabularies.json")
DEFAULT_SOURCE = os.path.expanduser(
    os.environ.get("TRIALS_CONTRACT", "~/ox/oxjobs/working/clinical-trials-schema/contract/fields.json"))
KEEP_FIELD_KEYS = ("path", "type", "nullable", "class", "filter", "sort", "group_by", "search", "fills", "twin", "note", "nested", "enum", "list_view_cap")

# Fields the contract added after their step had run over every trial: the API serves them once the build that fills
# them has (settings.CLINICAL_TRIALS_FILLED_STEPS lists this step; SCHEMA § 3.11, § 13; oxjob #3262).
LATER_STEPS = dict.fromkeys(("secondary_ids", "design_details", "conditions_mesh"), "day-one-additions")


def root(path):
    """A contract path's top-level field: `secondary_ids[].id` -> `secondary_ids`."""
    return re.split(r"[.\[]", path, maxsplit=1)[0]


def _later_step(row):
    """The row as the API reads it: a field under LATER_STEPS waits for that step (the contract's own is kept)."""
    step = LATER_STEPS.get(root(row["path"]))
    if step and row["fills"] != step:
        row = {**row, "fills": step, "contract_fills": row["fills"]}
    return row


def registry_keys(fields):
    """The `ids.<registry>` keys, read from that row's note ("keys: nct, eudract, ..."), unless the contract lists them."""
    for f in fields:
        if f["path"] == "ids.<registry>":
            if isinstance(f.get("keys"), list):
                return f["keys"]
            note = re.sub(r"\([^)]*\)", "", f.get("note") or "")   # "nct, ntr (NTR and NL numbers), ..."
            m = re.search(r"keys:\s*([^;]*)", note)
            if m:
                keys = [k.strip() for k in m.group(1).split(",") if k.strip()]
                bad = [k for k in keys if not re.fullmatch(r"[a-z0-9_]+", k)]
                if bad:
                    raise SystemExit(f"can't read registry keys {bad} from the ids.<registry> note")
                return keys
    raise SystemExit("contract has no ids.<registry> row with its keys")


def build(source):
    doc = json.load(open(source))
    fields = [_later_step({k: f.get(k) for k in KEEP_FIELD_KEYS}) for f in doc["fields"]]
    return {
        "about": "Copied from the clinical-trials schema contract by scripts/sync_clinical_trials_contract.py "
                 "(oxjob #3262); fields under the script's LATER_STEPS wait for their own build step (`contract_fills` "
                 "keeps the contract's). Edit upstream, then re-run the script.",
        "generated": doc.get("generated"),
        "registry_keys": registry_keys(doc["fields"]),
        "contract_version": doc.get("contract_version"),
        "fields": fields,
        "virtual": doc.get("virtual", []),
        "works_side": [{k: v for k, v in f.items() if k in KEEP_FIELD_KEYS} for f in doc.get("works_side", [])],
    }


def build_vocabularies(source, current):
    """The contract's vocabularies.json, each value dated: created_date the day it was first copied here,
    updated_date the day its content last changed (SCHEMA § 4: dated at first serving)."""
    doc = json.load(open(source))
    before = {row["id"]: row for vocab, rows in current.items() if not vocab.startswith("_") for row in rows}
    today = datetime.date.today().isoformat() + "T00:00:00"
    out = {"_about": "Copied from the clinical-trials schema contract's vocabularies.json by "
                     "scripts/sync_clinical_trials_contract.py (oxjob #3262). Edit upstream, then re-run the script."}
    for vocab, rows in doc.items():
        if vocab.startswith("_"):
            continue
        out[vocab] = []
        for row in rows:
            old = before.get(row["id"], {})
            content = {k: v for k, v in row.items() if k not in ("created_date", "updated_date")}
            same = old and {k: v for k, v in old.items() if k not in ("created_date", "updated_date")} == content
            out[vocab].append({**content, "created_date": old.get("created_date") or today,
                               "updated_date": old["updated_date"] if same else today})
    return out


def _sync(name, target, out, check):
    current = open(target).read() if os.path.exists(target) else ""
    if check:
        if out != current:
            print(f"clinical_trials/{name} is stale: re-run scripts/sync_clinical_trials_contract.py")
            return 1
        print(f"clinical_trials/{name} is current")
        return 0
    open(target, "w").write(out)
    print(f"wrote {target}" + (" (unchanged)" if out == current else ""))
    return 0


def _dump(doc):
    return json.dumps(doc, indent=1, ensure_ascii=False) + "\n"


def main(argv):
    check = "--check" in argv
    args = [a for a in argv if not a.startswith("--")]
    source = args[0] if args else DEFAULT_SOURCE
    vocab_source = os.path.join(os.path.dirname(source), "vocabularies.json")
    current_vocab = json.load(open(VOCAB_TARGET)) if os.path.exists(VOCAB_TARGET) else {}
    status = _sync("contract.json", TARGET, _dump(build(source)), check)
    if check:   # dates make a fresh copy differ day to day: compare content only
        content = lambda d: {v: [{k: x for k, x in r.items() if not k.endswith("_date")} for r in rows]
                             for v, rows in d.items() if not v.startswith("_")}
        fresh = content(build_vocabularies(vocab_source, current_vocab))
        if fresh != content(current_vocab):
            print("clinical_trials/vocabularies.json is stale: re-run scripts/sync_clinical_trials_contract.py")
            return 1
        print("clinical_trials/vocabularies.json is current")
        return status
    return status or _sync("vocabularies.json", VOCAB_TARGET,
                           _dump(build_vocabularies(vocab_source, current_vocab)), check)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
