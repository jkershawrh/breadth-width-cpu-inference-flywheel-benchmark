"""Run the pinned factory in a fresh job workspace without its reuse/cleanup CLI."""

import sys
from pathlib import Path


def main():
    factory_dir, output = map(Path, sys.argv[1:])
    sys.path.insert(0, str(factory_dir / "scripts"))
    from init_repo import get_matched_domains, scaffold_domains

    prompt = (output.parent / "prompt.txt").read_text(encoding="utf-8")
    domains = get_matched_domains(prompt)
    if not domains:
        print("No supported capability matched the prompt.", file=sys.stderr)
        return 42
    return scaffold_domains(prompt, output, domains)


if __name__ == "__main__":
    sys.exit(main())
