# Gauntlet: where citegrep should lose (pre-registered)

Written and committed **before** the gauntlet harness existed or ran. The
results file in this directory is produced afterwards by `gauntlet.py`; any
prediction that turns out wrong stays here, marked wrong in the results.

The point is to measure the tasks citegrep is *not* designed for, so the
README's "use rg instead" list rests on numbers, not on argument.

## Setup

- **Repositories:** the seven public repositories in `benchmarks/queries/`
  (httpx, cobra, express, disko, bubbletea, ky, neofetch), at the commits
  pinned there.
- **Oracle:** every tracked file at HEAD (`git ls-files`), the same snapshot
  citegrep indexes, matched line by line in Python. Neither tool under test
  is used to build the answer key.
- **citegrep:** the in-process search core, twice per task: default settings
  (`limit` 10) and the maximum (`limit` 50). A line counts as returned when it
  is inside a result's `shown` range and matches the task.
- **rg:** the command an agent would type for the task, run in the
  repository root with default ignore rules (so files rg skips by default,
  such as hidden directories, count against it).
- **Tokens:** `chars/3` of each tool's printed output.

## Categories, selection rules and predictions

Task selection is mechanical (rules below, fixed seed 0), so the tasks are not
hand-picked after seeing results. Each category keeps at most 5 tasks per
repository.

### G1. Every occurrence of a name
- **Task:** find every line containing a given identifier as a whole word.
- **Selection:** identifiers matching `[A-Za-z_][A-Za-z0-9_]{5,}` that occur as
  a whole word on 15–200 lines across at least 3 files.
- **rg:** `rg -n -w -F NAME`. **citegrep:** query `NAME`.
- **Metric:** share of oracle lines returned (line recall).
- **Prediction:** rg ≥ 0.95 median. citegrep default ≤ 0.50 median; citegrep
  max ≤ 0.80 median. **rg wins.**

### G2. Regular expressions
- **Task:** find every line matching a regex. citegrep has no regex, so it
  gets the regex as typed and, separately, a keyword written here in advance.
- **Patterns** (kept only if they match ≥ 3 lines in that repository):

  | Language | Regex | Keyword for citegrep |
  |---|---|---|
  | Python | `os\.environ\[` | `os.environ` |
  | Python | `except \w+ as \w+:` | `except` |
  | Python | `def test_\w+\(` | `test` |
  | Python | `raise \w+Error\(` | `raise` |
  | Go | `if err != nil \{` | `err` |
  | Go | `func \(\w+ \*\w+\) \w+\(` | `func` |
  | Go | `errors\.New\("` | `errors.New` |
  | Go | `t\.Run\("` | `t.Run` |
  | JS/TS | `require\(['"][\w./-]+['"]\)` | `require` |
  | JS/TS | `throw new \w+Error\(` | `throw` |
  | JS/TS | `\bawait \w+\(` | `await` |
  | Nix | `mkOption \{` | `mkOption` |
  | Nix | `mkIf \w+` | `mkIf` |
  | shell | `\$\{\w+:-` | `default` |
  | shell | `2>&1` | `2>&1` |
  | shell | `\[\[ -[a-z] ` | `test` |

- **rg:** `rg -n -e REGEX`. **citegrep:** query = regex, and query = keyword.
- **Metric:** line recall.
- **Prediction:** rg ≥ 0.95 median. citegrep ≤ 0.30 median with either query.
  **rg wins.**

### G3. Exact punctuation
- **Task:** find every line containing a literal string made mostly of
  punctuation: `2>&1`, `!= nil`, `=>`, `::`, `&&`, `||`, `->`, `:-`, `!==`,
  `?.`, `...`, `${` (kept only if ≥ 3 lines match).
- **rg:** `rg -n -F STRING`. **citegrep:** query `STRING`.
- **Metric:** line recall.
- **Prediction:** rg ≥ 0.95 median. citegrep ≤ 0.20 median. **rg wins.**

### G4. Case-sensitive names
- **Task:** find lines with one exact-case form of a word that also appears in
  another case.
- **Selection:** words of ≥ 3 letters where both the capitalized form and the
  all-lowercase form occur as whole words on ≥ 5 lines each. Task = the
  capitalized form.
- **rg:** `rg -n -s -w -F WORD`. **citegrep:** query `WORD`.
- **Metric:** precision: the share of returned results whose shown lines
  contain the exact-case word.
- **Prediction:** rg 1.00. citegrep < 0.80 median. **rg wins.**

### G5. Freshness
- **Task:** a new, unique function is added to a source file in a scratch
  clone, then searched for (a) before committing, (b) after committing but
  before re-indexing, (c) after re-indexing.
- **Metric:** found or not at each step, and the re-index time.
- **Prediction:** rg finds it at (a) and (b). citegrep misses (a) and (b) and
  finds (c). **rg wins** for anything not yet committed and indexed.

### G6. Files the index leaves out
- **Task:** for tracked text files that are not in the index (filtered by
  name, size, directory or secret rules), search for a word that occurs in
  that file only.
- **Selection:** up to 5 such files per repository; the word is the first
  (sorted) identifier of ≥ 6 characters unique to that file.
- **Metric:** found or not.
- **Prediction:** citegrep finds none. rg finds most, except files it also
  ignores by default. **rg wins.**

### G7. One search in a repository with no index yet
- **Task:** one query in a repository that has never been indexed.
- **Metric:** wall time for `citegrep index` + one `citegrep query`, against one
  `rg` run.
- **Prediction:** rg is faster in all seven repositories. **rg wins.**

### G8. Capabilities citegrep does not have
Not measured, declared: files *without* a match (`rg -L`), match counts
(`rg -c`), file lists (`rg -l`), arbitrary context (`-A/-B/-C`), multi-line
patterns (`rg -U`), replacement previews (`rg -r`), and searching uncommitted
or untracked files.

## What would prove these predictions wrong

Any category where citegrep's median meets or beats the threshold written
above. Those results are reported as wrong predictions, not quietly dropped.
