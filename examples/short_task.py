"""Synthetic input and weight reader for the short-task documentation."""
import argparse
import hashlib
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', type=Path, action='append', default=[])
    parser.add_argument('--weight', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = {'inputs': [hashlib.sha256(path.read_bytes()).hexdigest() for path in args.input]}
    if args.weight is not None:
        result['weight'] = hashlib.sha256(args.weight.read_bytes()).hexdigest()
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
