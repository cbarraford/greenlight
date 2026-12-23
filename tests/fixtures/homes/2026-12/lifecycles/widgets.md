# Widgets lifecycle

1. `mr_open` — An MR exists for the branch. Owner: agent.
2. `ci_green` — The head pipeline succeeded. Owner: CI.
3. `verified` — A fresh verifier passed it. Owner: agent.
4. `ready` — Not a draft. Owner: me.
5. `merge` — The forge reports it mergeable. Owner: me.
