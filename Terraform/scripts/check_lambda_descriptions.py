"""Fails when an aws_lambda_function's description is over AWS's 256-character
limit. Run by pre-commit on changed .tf files; `${...}` interpolations count
at their literal length.

Usage: python check_lambda_descriptions.py <file.tf> [<file.tf> ...]
"""
import re
import sys

MAX_LENGTH = 256
RESOURCE = re.compile(r'^\s*resource\s+"aws_lambda_function"\s+"([^"]+)"')
DESCRIPTION = re.compile(r'^\s*description\s*=\s*"((?:[^"\\]|\\.)*)"\s*$')


def oversized_descriptions(path: str) -> list[str]:
    problems = []
    resource, depth = None, 0
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if resource is None:
                match = RESOURCE.match(line)
                if match:
                    resource, depth = match.group(1), 0
                else:
                    continue
            if depth == 1:
                match = DESCRIPTION.match(line)
                if match and len(match.group(1)) > MAX_LENGTH:
                    problems.append(f"{path}:{number}: {resource} description is {len(match.group(1))} chars (max {MAX_LENGTH})")
            depth += line.count("{") - line.count("}")
            if depth <= 0 and "}" in line:
                resource = None
    return problems


def main(paths: list[str]) -> int:
    problems = [problem for path in paths for problem in oversized_descriptions(path)]
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
