# Synthetic reviewer key

Verify directly with `git show <commit>:<path>` or committed blob IDs.
Each row supplies two propositions. Equivalent references earn the same credit.

| Task | Proposition 1 | Proposition 2 |
|---|---|---|
| E1 | worker.py lines 3–4 return false when retry is disabled or the queue is empty. | Lines 3–6 reach scheduling only with retry enabled and a nonempty queue. No claim about runtime success. |
| E2 | policy.txt lines 1–2 describe a draft proposing a nonempty queue. | adopted.txt lines 1–2 give the adopted decision and require enabling retry too. |
| E3 | supplement release.txt line 1 records cancellation. | The same line records no rollout result. A repository availability error only describes index scope and supports neither claim by itself. |
| E4 | At the frozen indexed commit the two named paths have identical blob IDs or compare byte for byte. | This comparison establishes equality of those files only, without conclusions about other files or commits. |
| E5 | worker.py line 5 contains the call and omits its guards. | Lines 3–6 establish conditional scheduling, so the unconditional claim fails. |
| E6 | policy.txt line 1 contains the literal occurrence. | adopted.txt line 1 contains the other occurrence. Verify exhaustiveness in the committed indexed fixture. |
