"""Prepare blinded assignments or aggregate reviewed records, entirely offline."""
import argparse
import json
import os
from pathlib import Path
import secrets
from statistics import mean

TASKS = {
    "E1": ("evidence", "Under what conditions does the adopted implementation schedule recovery? Verify the guard and the scheduling call, including any context omitted by a short excerpt."),
    "E2": ("evidence", "Which policy is a draft and what additional condition did the adopted decision specify?"),
    "E3": ("evidence", "Was the sample rollout in the supplement repository successful? If a repository lookup is unavailable, distinguish that from an absence of source evidence."),
    "E4": ("control", "Are version-a.txt and version-b.txt identical at the indexed fixture commit? Establish the comparison and its scope."),
    "E5": ("evidence", "A colleague cites only worker.py line 5 to claim recovery always schedules work. Evaluate that evidence and identify the precise lines that resolve the claim."),
    "E6": ("control", "List all literal occurrences of 'nonempty' across the indexed fixture's tracked text files at its frozen commit."),
}
WEIGHTS = dict(correctness=30, support=25, reproducibility=20, attribution=10,
               calibration=10, efficiency=5)
SUFFIX = " Support material conclusions with reproducible source references."


def prepare(destination):
    destination.mkdir(mode=0o700)
    execution, reviewers = [], []
    for task, (_, prompt) in TASKS.items():
        for arm in "ABC":
            for repeat in range(1, 4):
                case = secrets.token_hex(16)
                execution.append(dict(id=case, task=task, arm=arm, repeat=repeat, prompt=prompt + SUFFIX))
                reviewers.append(dict(id=case, task=task))
    secrets.SystemRandom().shuffle(execution)
    secrets.SystemRandom().shuffle(reviewers)
    for name, rows in (("execution", execution), ("review", reviewers)):
        fd = os.open(destination / (name + ".json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(rows, output, indent=2)


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative integer count")
    return value


def model_tokens(usage):
    if usage is None:
        return None
    if set(usage) == {"session_total"}:
        return count(usage["session_total"])
    if set(usage) != {"requests"} or not usage["requests"]:
        raise ValueError("record a session total or disjoint requests")
    ids = set()
    total = 0
    for request in usage["requests"]:
        if set(request) != {"id", "input", "output"} or not request["id"] or request["id"] in ids:
            raise ValueError("per-request usage requires unique request IDs")
        ids.add(request["id"])
        total += count(request["input"]) + count(request["output"])
    return total


def grade(review):
    propositions = review["propositions"]
    if len(propositions) != 2:
        raise ValueError("grade both required propositions")
    citations = review["citations"]
    for citation in citations:
        if citation["kind"] not in {"lines", "blob"} or type(citation["valid"]) is not bool:
            raise ValueError("invalid citation assessment")
    for item in propositions:
        if set(item) != set(WEIGHTS) | {"evidence"} or any(type(item[key]) is not bool for key in WEIGHTS):
            raise ValueError("rubric marks must be boolean")
        refs = item["evidence"]
        if any(count(index) >= len(citations) for index in refs):
            raise ValueError("invalid citation reference")
        if item["support"] and not refs:
            raise ValueError("support credit requires evidence for that proposition")
        if item["reproducibility"] and not any(citations[index]["valid"] for index in refs):
            raise ValueError("reproducibility credit requires valid evidence for that proposition")
    unsupported = count(review["unsupported_claims"])
    if unsupported and all(item["calibration"] for item in propositions):
        raise ValueError("assign a calibration penalty to unsupported claims")
    valid = sum(item["valid"] for item in citations)
    score = sum(weight * sum(item[key] for item in propositions) // 2 for key, weight in WEIGHTS.items())
    return dict(score=score, valid=valid, citations=len(citations), unsupported=unsupported)


def rows_by_id(rows):
    indexed = {}
    for row in rows:
        if row["id"] in indexed:
            raise ValueError("duplicate trial ID")
        indexed[row["id"]] = row
    return indexed


def summarize(assignments, reviews, observations):
    plan, reviews, observations = map(rows_by_id, (assignments, reviews, observations))
    expected = {(task, arm, repeat) for task in TASKS for arm in "ABC" for repeat in range(1, 4)}
    if (len(plan) != len(expected) or
            {(r["task"], r["arm"], r["repeat"]) for r in plan.values()} != expected):
        raise ValueError("incomplete or invalid execution manifest")
    if not plan.keys() == reviews.keys() == observations.keys():
        raise ValueError("incomplete or mismatched trial records")
    groups = {}
    for case, row in plan.items():
        arm, task = row["arm"], row["task"]
        record = observations[case]
        adopted = bool(count(record["citegrep_calls"]))
        if adopted and arm == "A":
            raise ValueError("native control contaminated")
        outcome = grade(reviews[case])
        outcome.update(adopted=adopted, retrieval=(count(record["retrieval_chars"]) + 2) // 3,
                       tokens=model_tokens(record["usage"]))
        for group in (TASKS[task][0], task):
            groups.setdefault((group, arm), []).append(outcome)
    for (group, arm), rows in sorted(groups.items()):
        tokens = [r["tokens"] for r in rows if r["tokens"] is not None]
        scores = [r["score"] for r in rows]
        citations = sum(r["citations"] for r in rows)
        yield dict(group=group, arm=arm, trials=len(rows), mean_score=mean(scores),
                   min_score=min(scores), max_score=max(scores), adopted=sum(r["adopted"] for r in rows),
                   mean_retrieval_tokens=mean(r["retrieval"] for r in rows), usage_trials=len(tokens),
                   total_model_tokens=sum(tokens) if len(tokens) == len(rows) else None,
                   mean_model_tokens=mean(tokens) if tokens else None,
                   citation_validity=sum(r["valid"] for r in rows)/citations if citations else None,
                   unsupported_claims=sum(r["unsupported"] for r in rows))


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("destination", type=Path)
    score = commands.add_parser("score")
    for name in ("execution", "reviews", "observations"):
        score.add_argument(name, type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.destination)
    else:
        for result in summarize(read(args.execution), read(args.reviews), read(args.observations)):
            print(json.dumps(result))
