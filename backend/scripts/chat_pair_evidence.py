"""Export, replay, and blindly review a frozen Chinese /chat comparison without a provider."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evaluation.chat_pair_evidence import blinded_results, export, make_blind, recompute


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    encoded = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if path is None:
        print(encoded, end="")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as target:
        target.write(encoded)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("export", help="export allowed fields from an original synthetic-business Docker run")
    pack.add_argument("report", type=Path)
    pack.add_argument("--reviews", type=Path, help="existing annotated historical review file")
    pack.add_argument("--output", type=Path, required=True)
    replay = commands.add_parser("replay", help="recompute automatic and recorded review scores")
    replay.add_argument("packet", type=Path)
    replay.add_argument("--output", type=Path)
    blind = commands.add_parser("blind", help="create anonymized cards and a separate, private mapping")
    blind.add_argument("packet", type=Path)
    blind.add_argument("--form", type=Path, required=True)
    blind.add_argument("--key", type=Path, required=True)
    blind.add_argument("--case", action="append", default=[], help="blind both arms for this case; repeatable")
    grade = commands.add_parser("grade", help="validate blind review quotes and calculate case outcomes")
    grade.add_argument("packet", type=Path)
    grade.add_argument("--form", type=Path, required=True)
    grade.add_argument("--key", type=Path, required=True)
    grade.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "export":
            raw = args.report.read_bytes()
            result = export(json.loads(raw), hashlib.sha256(raw).hexdigest(), read(args.reviews) if args.reviews else None)
            save(args.output, result)
        elif args.command == "blind":
            if args.form.resolve() == args.key.resolve() or args.form.exists() or args.key.exists():
                raise ValueError("choose distinct new files for the blind form and its private key")
            form, key = make_blind(read(args.packet), args.case)
            save(args.key, key)
            save(args.form, form)
        elif args.command == "grade":
            save(args.output, blinded_results(read(args.packet), read(args.form), read(args.key)))
        else:
            save(args.output, recompute(read(args.packet)))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(2, f"{type(exc).__name__}: {exc}\n")


if __name__ == "__main__":
    main()
