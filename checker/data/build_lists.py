"""Build first_names.txt and common_words.txt for redaction (checker/redact.py).

    python checker/data/build_lists.py baby-names.csv scowl-2020.12.07/

- first_names.txt: every name in the US Social Security Administration's top
  1,000 for any year from 1900 to 2008 (national data, as republished in
  https://github.com/hadley/data-baby-names, baby-names.csv), lower case,
  letters only, two letters or more. A work of the US federal government.
- common_words.txt: the lower-case words of SCOWL (Spell Checker Oriented
  Word Lists, http://wordlist.aspell.net/, release 2020.12.07), english-words
  and american-words, sizes 10 and 20: the common English words. Copyright
  Kevin Atkinson; see NOTICE for the permission notice.

The first is what makes a capitalised word a first name; the second keeps a
first name that is also a common word ("Mark", "Rose", "Will") from being
replaced on its own, and decides whether the word after a first name is a
surname.
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIRST_YEAR, LAST_SIZE = 1900, 20


def main(csv_path: str, scowl_dir: str) -> None:
    names = sorted({r["name"].lower() for r in csv.DictReader(open(csv_path, newline=""))
                    if int(r["year"]) >= FIRST_YEAR and r["name"].isalpha() and len(r["name"]) > 1})
    final = next(Path(scowl_dir).glob("**/final"))
    words: set[str] = set()
    for f in final.iterdir():
        kind, _, size = f.name.rpartition(".")
        if kind in ("english-words", "american-words") and size.isdigit() and int(size) <= LAST_SIZE:
            words |= {w.strip() for w in f.read_text(encoding="latin-1").splitlines() if w.strip().islower()}
    (HERE / "first_names.txt").write_text(
        f"# First names: SSA top 1,000 per year, {FIRST_YEAR} to 2008, lower case. Built by build_lists.py; source and licence in NOTICE.\n"
        + "\n".join(names) + "\n")
    (HERE / "common_words.txt").write_text(
        f"# Common English words: SCOWL 2020.12.07, english-words and american-words, sizes 10 to {LAST_SIZE}, "
        "lower case. Built by build_lists.py; copyright and permission notice in NOTICE.\n"
        + "\n".join(sorted(words)) + "\n")
    print(len(names), "first names,", len(words), "common words")


if __name__ == "__main__":
    main(*sys.argv[1:3])
