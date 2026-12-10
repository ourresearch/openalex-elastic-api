"""Copy the clinical-trials schema contract into this repo (oxjob #3262).

The schema is owned upstream (its `contract/fields.json`, one row per field: path, type, filter/sort/group_by/search
flags, which build step fills it). clinical_trials/fields.py and schemas.py are built from the copy at
clinical_trials/contract.json when the app boots, so a schema change is a re-run of this script, not a rewrite.

    PYTHONPATH=. venv/bin/python scripts/sync_clinical_trials_contract.py [path/to/fields.json] [--check]

Keeps only what the API reads (fields, virtual, works_side, registry_keys, generated, contract_version). --check exits 1 when the copy is stale.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET = os.path.join(HERE, "clinical_trials", "contract.json")
DEFAULT_SOURCE = os.path.expanduser(
    os.environ.get("TRIALS_CONTRACT", "~/ox/oxjobs/working/clinical-trials-schema/contract/fields.json"))
KEEP_FIELD_KEYS = ("path", "type", "nullable", "class", "filter", "sort", "group_by", "search", "fills", "twin", "note", "nested", "enum", "list_view_cap")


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
    fields = [{k: f.get(k) for k in KEEP_FIELD_KEYS} for f in doc["fields"]]
    return {
        "about": "Copied from the clinical-trials schema contract by scripts/sync_clinical_trials_contract.py "
                 "(oxjob #3262). Edit upstream, then re-run the script.",
        "generated": doc.get("generated"),
        "registry_keys": registry_keys(doc["fields"]),
        "contract_version": doc.get("contract_version"),
        "fields": fields,
        "virtual": doc.get("virtual", []),
        "works_side": [{k: v for k, v in f.items() if k in KEEP_FIELD_KEYS} for f in doc.get("works_side", [])],
    }


def main(argv):
    check = "--check" in argv
    args = [a for a in argv if not a.startswith("--")]
    out = json.dumps(build(args[0] if args else DEFAULT_SOURCE), indent=1, ensure_ascii=False) + "\n"
    current = open(TARGET).read() if os.path.exists(TARGET) else ""
    if check:
        if out != current:
            print("clinical_trials/contract.json is stale: re-run scripts/sync_clinical_trials_contract.py")
            return 1
        print("clinical_trials/contract.json is current")
        return 0
    open(TARGET, "w").write(out)
    print(f"wrote {TARGET}" + (" (unchanged)" if out == current else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
