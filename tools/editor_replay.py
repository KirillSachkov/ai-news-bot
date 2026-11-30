"""Report agreement by class from an exported, labeled editorial comparison."""
import argparse
from collections import Counter
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path,
                        default=Path(__file__).resolve().parents[1] / "docs/editor-calibration.json")
    parser.add_argument("--split", choices=["calibration", "holdout"], default="holdout")
    args = parser.parse_args()
    cases = [case for case in json.loads(args.file.read_text()) if case["split"] == args.split]
    for model in sorted({model for case in cases for model in case["predicted"]}):
        pairs = Counter((case["label"], case["predicted"].get(model)) for case in cases)
        correct = sum(n for (expected, answer), n in pairs.items() if expected == answer)
        print("%s: %s/%s" % (model, correct, len(cases)))
        for (expected, answer), n in sorted(pairs.items(), key=str):
            if expected != answer:
                print("  %s -> %s: %s" % (expected, answer, n))


if __name__ == "__main__":
    main()
