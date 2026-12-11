# Focused review brief

Use this brief for advisory shadow reviews. Give each reviewer the same goal, diff, and candidate source. Keep the normal review and merge decisions independent of these results.

1. **Behavior and scope.** Map each requested behavior to its normal entry point. Trace every substantial hunk back to the goal. Inspect registration, configuration, and neighboring callers when the diff crosses a component boundary.
2. **State between steps.** Pick the relevant multi-step flow. Check how stale state, retries, existing data, partial failures, or competing actions affect the user-visible result and persisted state.
3. **Authority and side effects.** When authority or sensitive data changes, trace the permission check and the effects of both allowed and denied requests. Check what gets written, sent, or disclosed.

Report confirmed defects under **Findings**. For each, give the location, triggering condition, expected result, observed result or static proof, and user impact. Leave **Findings** empty when there is no confirmed defect. Put specific unrun checks and missing required evidence under **Unproven**. Put behavior that is correct and the evidence supporting it under **Checked**. Report only.
