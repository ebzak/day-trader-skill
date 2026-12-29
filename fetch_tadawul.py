import py_compile
import re
import subprocess
import sys
from pathlib import Path

TARGET_FILE = Path("fetch_tadawul.py")
LINE_HINT = 269
STRANGLER_RE = re.compile(r"(?m)^Ran \d+ tests? in \d+(?:\.\d+)?s\s*\r?\n?")


def show_context(lines: list[str], center_line: int, radius: int = 8, label: str = "Context") -> None:
    start = max(0, center_line - 1 - radius)
    end = min(len(lines), center_line + radius)
    print(f"\n--- {label} (lines {start + 1}..{end} of {len(lines)}) ---")
    for idx in range(start, end):
        marker = ">>" if (idx + 1) == center_line else "  "
        print(f"{marker} {idx + 1:4d}: {lines[idx]}", end="")
    print("\n" + "-" * 50)


def main() -> int:
    if not TARGET_FILE.exists():
        print(f"Error: {TARGET_FILE} not found in {Path.cwd()}", file=sys.stderr)
        return 1

    original_text = TARGET_FILE.read_text(encoding="utf-8")
    original_lines = original_text.splitlines(keepends=True)

    # Show context around line 269 before editing
    show_context(original_lines, LINE_HINT, radius=8, label="Before edit")

    # Replace/remove stray 'Ran <N> tests in <X>s' line(s)
    matches = list(STRANGLER_RE.finditer(original_text))
    if not matches:
        print("No stray 'Ran ... tests in ...s' line matched; checking syntax directly.")
        cleaned_text = original_text
    else:
        print(f"Found {len(matches)} stray unittest summary line(s); removing...")
        cleaned_text = STRANGLER_RE.sub("", original_text)
        TARGET_FILE.write_text(cleaned_text, encoding="utf-8")

        cleaned_lines = cleaned_text.splitlines(keepends=True)
        show_context(cleaned_lines, LINE_HINT, radius=8, label="After edit")

    # Compile check to ensure syntax is valid
    try:
        py_compile.compile(str(TARGET_FILE), doraise=True)
        print(f"Syntax check passed for {TARGET_FILE}.")
    except py_compile.PyCompileError as exc:
        print(f"Syntax check failed:\n{exc}", file=sys.stderr)
        return 1

    # Re-run full unittest suite
    print("\nRunning unittest discovery...\n")
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        check=False,
    )
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
