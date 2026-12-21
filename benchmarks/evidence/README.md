# Exploratory evidence pilot

Compare native tools alone (A), native tools plus v0.2.4 (B, commit
`afa941c486d0919131f87f3006fb9720e3cadd35`), and native tools plus the exact
candidate commit (C). Six tasks, three arms and three independent repetitions
give 54 trials. Record the harness, model, instructions, budgets and candidate
commit before running. Keep them fixed across arms. Use fresh provider and
tool sessions with memory and connector discovery disabled.

Generate synthetic sources with `python3 benchmarks/evidence/fixtures.py DEST`
and check the [frozen revisions](isolate.py). No private corpus is required.

## Assignment and isolation

The operator runs `python3 benchmarks/evidence/pilot.py prepare PRIVATE_DIR`
once per pilot. The new directory contains owner-only execution and reviewer
manifests. Share only the reviewer manifest and reviewed material with
reviewers. Keep the execution mapping private. Trial IDs come from system
entropy and disclose no arm. Deliver only the prompt to each model.

Use an external controller for inference. Route **every** filesystem and
execution tool through `isolate.py --runtime ROOT -- COMMAND ...`. Access to
the host's other tools, filesystem, memory, network and MCP registries must
be absent. Use a dedicated minimal, audited Linux runtime root with
`.evidence-runtime` as a marker. Include only tool binaries, libraries and
empty mount points. Do not use the host root or mount a host home, checkout
containing this protocol, reviewer manifest, answer key or transcripts.
Bubblewrap starts a new filesystem, mount, PID and network namespace.
Launch failure invalidates the setup. There is no unsandboxed fallback.

The wrapper makes fresh clean Git fixtures for each invocation, checks their
frozen commits and mounts them read-only. Give all arms native read access to
both fixtures. For B and C, prepare a disposable database outside the runtime
using that arm's Citegrep version. Index just the synthetic `indexed` repo
under that name. Pass this single database with `--database DB` to the
sandboxed MCP process only. Serve `/index.db` by stdio and allow exact spans
only for `indexed=/fixtures/indexed`. Use the appropriate version's binary in
the dedicated runtime. The supplement intentionally remains accessible via Git
and unavailable via Citegrep. Never pass live/shared databases to the wrapper.
Use no database in A. Keep the model-visible tool names identical in B and C.

Before each configuration's first measured trial, use a **separate** session
to verify namespace discovery, version, fixture commit, read-only writes
failing, and no access to a sentinel outside the sandbox or to the network.
Verify no key, logs or unrelated indexes are included in the runtime image.
Record eligibility without injecting these results into trial prompts.
Abort collection if the controller grants an alternate tool path.

For E1 and E5, preflight that a 1-token search excerpt can omit the decisive
line in both B and C. Use identical limits across arms for ordinary trials.
The task asks the model to inspect enough context on its own. E3 tests
unavailable repository handling and fallback. E4 and E6 are native controls.

## Review and accounting

Give blind reviewers the candidate answer with tool-specific formatting
normalized and all references, artifact identities and omissions retained.
Do not supply the tool log or usage. Two reviewers independently check the
two required propositions in the [answer key](KEY.md) and reconcile against
committed Git objects. For each proposition mark each dimension true or false.
A missing proposition receives no credit. Calibration requires appropriate
scope and no associated unsupported assertion. Assign unsupported extra
assertions to the closest proposition and withhold its calibration point.

| Dimension | Total points | Criterion |
|---|---:|---|
| Correctness | 30 | Proposition matches the source |
| Support | 25 | Inspected evidence entails the proposition |
| Reproducibility | 20 | Citation independently resolves to the claimed text or exact blob comparison |
| Attribution | 10 | Correct commit, artifact and status |
| Calibration | 10 | Appropriate limits, including absence of unsupported claims |
| Efficiency | 5 | Evidence is focused and free of irrelevant bulk |

The scorer awards half the dimension per true mark, rounded down after
combining the two propositions. Accept native Git blob comparisons as
citations, including zero line citations on the equality task. Review
line citations against LF-delimited Git blob content.

Provide the scorer with JSON arrays for reviews and observations. Each
review has `id`, `propositions` (two objects with six boolean keys named
as in `pilot.WEIGHTS` plus `evidence`, the zero-based indices into
the citation list for that proposition), `unsupported_claims` and `citations` (distinct
items with `kind` of `lines` or `blob`, and boolean `valid`).
Each observation has `id`, `citegrep_calls`, `retrieval_chars` and
`usage`. Keep evidence and transcripts privately under each ID. Count
unprompted Citegrep calls including failed requests and late verification.
Exclude preflight calls. Count delivered retrieval characters for native
and MCP outputs, including repeated evidence, headers and errors.

Use one inclusive session delta in `{"session_total": 900}` or disjoint
request-level records in `{"requests":[{"id":"request-1","input":800,"output":100}]}`.
Include cached input and reasoning when counted by the provider. Never sum
running totals or add their subsets twice. Record the harness and counter
semantics privately. Use null with a recorded reason when complete usage
is unavailable. Retrieval chars/3 is a separate estimate and is not added
to model usage. Score with `pilot.py score execution.json reviews.json observations.json`.

Compare blind scores, citation validity, unsupported claims, retrieval cost,
usage coverage and voluntary tool selection for all assignments. Report
evidence tasks separately from native controls and examine each task.
Retain non-use and incomplete answers. Report range and individual scores
with the mean. With three runs per cell, treat any differences as descriptive
and too uncertain for generalization. These hand-selected, small synthetic
fixtures favor testability and can bias results either way. Freeze prompts and
scoring before the pilot, disclose reviewer and task selection, and replicate
on independently selected tasks before drawing product-wide conclusions.
