# Focused review shadow trial

Keep the [focused brief](../prompts/review-shadow.md) advisory. It reduced triage noise in this trial, while both briefs still missed five of the six known behavior or scope issues from the original pilot.

## Method

Replayed all nine pilot fixtures and added four fresh cases. The fresh set contained two known defects (answering one of two same-text questions and applying name normalization through both entry points) and two clean changes (rejecting an unknown check and exercising a denied report without altering the journal). Verified the four labels by executing the relevant functions with isolated inputs.

The control reused the pilot’s condensed version of the general review brief. The focused arm used the new brief’s three passes. Each pair received identical goals, diffs, and source excerpts, with matching input hashes. Used fresh, tool-free Ollama calls to Gemma 4 (`gemma4:latest`, digest prefix `c6eb396dbd59`) for both arms, alternating the order by case. Both arms had the same output schema, two-minute cap, and generation limit. All 26 calls completed and returned structured results. The reviewers saw neither the expected findings nor the other arm’s results.

## Results

| Measure | General | Focused |
| --- | ---: | ---: |
| Original pilot known behavior or scope defects confirmed | 1 / 6 | 1 / 6 |
| Fresh known defects confirmed | 1 / 2 | 2 / 2 |
| Known defects missed across both sets | 6 | 5 |
| False alarms contradicted by the case evidence | 6 | 4 |
| Unsupported defect claims | 8 | 1 |
| Correct or neutral observations filed as findings | 8 | 6 |
| Total finding entries requiring triage without a confirmed defect | 22 | 11 |
| Model review time across all cases | 217.5 s | 162.0 s |
| Median model review time per case | 12.5 s | 8.4 s |

The focused brief put the missing PDF denial test under **Unproven**. Both briefs found the tag removal normalization defect and the same-text question defect. Only the focused brief found that batch normalization was missing. Both misclassified the clean unknown-check rejection as a defect. The original pilot’s separate missing-test case is a proof gap and is excluded from the runtime and scope recall denominator.

The historical labels were adjudicated against the pilot fixtures and their prior reproductions. This trial did not repeat live macOS peer SSH, real Gemini retries, or native dashboard capture on the historical revisions. It also did not measure reviewer performance with tools, other models, or adjudicator time. The timing figures cover model calls only. The focused brief stays outside production review and merge decisions.


## Existing reviewer runner

Ran each focused job separately using Greenlight’s existing read-only review runner on fresh synthetic cases. Claude hit its usage limit. The Codex fallback completed all three jobs. It found the batch entry-point defect and the same-text question defect, and left Findings empty for the clean permission case. It also flagged a retry after the question ID is gone. An isolated execution confirmed that the previous function returned an empty list and the candidate raises `StopIteration`. This separate smoke test is outside the paired timing and recall figures.
