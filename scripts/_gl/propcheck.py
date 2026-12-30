"""Stdlib-only deterministic property-based & finite-state model verification engine.

Tier-0 leaf module under `scripts/_gl/`: zero imports from sibling `scripts/*.py`
modules and zero third-party dependencies. Provides:
  - Seeded deterministic `Gen[T]` generators with composable shrinking.
  - Replay tokens (`encode_replay` / `decode_replay`) for reproducing any failure.
  - `check_property(...)` with automatic greedy counterexample minimization.
  - `check_state_machine(...)` with delta-debugging action-sequence & arg shrinking.
"""
from __future__ import annotations

import base64
import json
import random
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class Gen[T]:
    """A seeded value generator paired with a deterministic shrinker."""

    sample: Callable[[random.Random], T]
    shrink: Callable[[T], Iterator[T]]
    contains: Callable[[Any], bool] | None = None


@dataclass(frozen=True)
class PropertyFailure:
    """Minimized counterexample from a failed property check."""

    name: str
    seed: int
    example_index: int
    original: Any
    minimal: Any
    shrink_steps: int
    error: str
    replay_token: str


@dataclass(frozen=True)
class PropertyReport:
    """Outcome of running `check_property`."""

    name: str
    seed: int
    examples_run: int
    passed: bool
    failure: PropertyFailure | None = None


@dataclass(frozen=True)
class Step:
    """One transition in a stateful model-check trace."""

    rule: str
    arg: Any = None

    def to_json(self) -> list[Any]:
        return [self.rule, self.arg]


@dataclass(frozen=True)
class Rule[S]:
    """A finite-state machine transition rule with optional guard and arg generator."""

    name: str
    arg_gen: Gen[Any]
    apply: Callable[[S, Any], None]
    guard: Callable[[S], bool] | None = None


class StateMachine(Protocol):
    """Protocol implemented by stateful verification models."""

    def check_invariants(self) -> None:
        """Assert all invariants hold in the current state."""
        ...


@dataclass(frozen=True)
class StateMachineFailure:
    """Minimized failing action sequence from a stateful model check."""

    name: str
    seed: int
    trial_index: int
    original_steps: tuple[Step, ...]
    minimal_steps: tuple[Step, ...]
    shrink_steps: int
    error: str
    replay_token: str


@dataclass(frozen=True)
class StateMachineReport:
    """Outcome of running `check_state_machine`."""

    name: str
    seed: int
    trials_run: int
    passed: bool
    failure: StateMachineFailure | None = None


def _safe_json(value: Any) -> Any:
    """Convert arbitrary values into JSON-serializable data for replay tokens and dedup keys."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Step):
        return [value.rule, _safe_json(value.arg)]
    if isinstance(value, dict):
        return {str(k): _safe_json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_safe_json(v) for v in value]
    return repr(value)


def _dedup_key(value: Any) -> str:
    try:
        return json.dumps(_safe_json(value), sort_keys=True, separators=(",", ":"))
    except TypeError:
        return repr(value)


def encode_replay(name: str, seed: int, payload: Any) -> str:
    """Encode a deterministic replay token containing suite name, seed, and minimal input."""
    raw = json.dumps(
        {"n": name, "s": int(seed), "v": _safe_json(payload)},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_replay(token: str) -> dict[str, Any]:
    """Decode a replay token created by `encode_replay`."""
    pad = "=" * (-len(token) % 4)
    raw = base64.urlsafe_b64decode((token + pad).encode("ascii"))
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not {"n", "s", "v"} <= set(data):
        raise ValueError("invalid replay token")
    return data


# ---------------------------------------------------------------------------
# Composable generators & shrinkers
# ---------------------------------------------------------------------------

def _no_shrink(_val: Any) -> Iterator[Any]:
    return iter(())


def just[T](value: T) -> Gen[T]:
    return Gen(
        sample=lambda _rng: value,
        shrink=_no_shrink,
        contains=lambda v: type(v) is type(value) and v == value,
    )


def booleans(true_prob: float = 0.5) -> Gen[bool]:
    def _sample(rng: random.Random) -> bool:
        return rng.random() < true_prob

    def _shrink(val: bool) -> Iterator[bool]:
        if isinstance(val, bool) and val:
            yield False

    return Gen(sample=_sample, shrink=_shrink, contains=lambda v: isinstance(v, bool))


def integers(lo: int, hi: int) -> Gen[int]:
    if lo > hi:
        raise ValueError(f"integers range invalid: {lo} > {hi}")
    target = 0 if lo <= 0 <= hi else lo

    def _contains(val: Any) -> bool:
        return isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi

    def _shrink(val: int) -> Iterator[int]:
        if not _contains(val) or val == target:
            return
        yield target
        diff = val - target
        step = diff // 2
        seen = {val, target}
        while step != 0:
            cand = val - step
            if lo <= cand <= hi and cand not in seen:
                seen.add(cand)
                yield cand
            step = int(step / 2)

    return Gen(sample=lambda rng: rng.randint(lo, hi), shrink=_shrink, contains=_contains)


def sampled_from[T](values: Sequence[T]) -> Gen[T]:
    items = tuple(values)
    if not items:
        raise ValueError("sampled_from requires at least one value")

    def _contains(val: Any) -> bool:
        return any(type(val) is type(item) and val == item for item in items)

    def _shrink(val: T) -> Iterator[T]:
        idx = next((i for i, item in enumerate(items) if type(val) is type(item) and val == item), None)
        if idx is None:
            return
        for i in range(idx):
            yield items[i]

    return Gen(sample=lambda rng: rng.choice(items), shrink=_shrink, contains=_contains)


def optional[T](inner: Gen[T], *, none_prob: float = 0.25) -> Gen[T | None]:
    def _contains(val: Any) -> bool:
        return val is None or (inner.contains is None or inner.contains(val))

    def _sample(rng: random.Random) -> T | None:
        return None if rng.random() < none_prob else inner.sample(rng)

    def _shrink(val: T | None) -> Iterator[T | None]:
        if val is None or not _contains(val):
            return
        yield None
        yield from inner.shrink(val)

    return Gen(sample=_sample, shrink=_shrink, contains=_contains)


def one_of(*gens: Gen[Any]) -> Gen[Any]:
    if not gens:
        raise ValueError("one_of requires at least one generator")

    def _contains(val: Any) -> bool:
        return any(g.contains is None or g.contains(val) for g in gens)

    def _sample(rng: random.Random) -> Any:
        return rng.choice(gens).sample(rng)

    def _shrink(val: Any) -> Iterator[Any]:
        seen: set[str] = {_dedup_key(val)}
        for g in gens:
            if g.contains is not None and not g.contains(val):
                continue
            try:
                for cand in g.shrink(val):
                    if g.contains is not None and not g.contains(cand):
                        continue
                    k = _dedup_key(cand)
                    if k not in seen:
                        seen.add(k)
                        yield cand
            except (TypeError, ValueError, KeyError, IndexError):
                continue

    return Gen(sample=_sample, shrink=_shrink, contains=_contains)


def _chunk_removals(n: int, min_size: int) -> Iterator[tuple[int, int]]:
    """Yield `(start, end)` slices to drop in descending chunk sizes (ddmin style)."""
    if n <= min_size:
        return
    if min_size == 0:
        yield (0, n)
    chunk = max(1, n // 2)
    while chunk >= 1:
        for start in range(0, n, chunk):
            end = min(n, start + chunk)
            if n - (end - start) >= min_size:
                yield (start, end)
        if chunk == 1:
            break
        chunk //= 2


def text(alphabet: str, *, min_size: int = 0, max_size: int = 24) -> Gen[str]:
    if not alphabet or min_size < 0 or max_size < min_size:
        raise ValueError("invalid text generator arguments")
    simplest = alphabet[0]
    allowed = frozenset(alphabet)

    def _contains(val: Any) -> bool:
        return isinstance(val, str) and min_size <= len(val) <= max_size and all(ch in allowed for ch in val)

    def _sample(rng: random.Random) -> str:
        n = rng.randint(min_size, max_size)
        return "".join(rng.choice(alphabet) for _ in range(n))

    def _shrink(val: str) -> Iterator[str]:
        if not _contains(val):
            return
        for start, end in _chunk_removals(len(val), min_size):
            yield val[:start] + val[end:]
        for i, ch in enumerate(val):
            if ch != simplest:
                yield val[:i] + simplest + val[i + 1 :]

    return Gen(sample=_sample, shrink=_shrink, contains=_contains)


def lists[T](elem: Gen[T], *, min_size: int = 0, max_size: int = 10) -> Gen[list[T]]:
    if min_size < 0 or max_size < min_size:
        raise ValueError("invalid lists generator arguments")

    def _contains(val: Any) -> bool:
        return (
            isinstance(val, list)
            and min_size <= len(val) <= max_size
            and (elem.contains is None or all(elem.contains(x) for x in val))
        )

    def _sample(rng: random.Random) -> list[T]:
        return [elem.sample(rng) for _ in range(rng.randint(min_size, max_size))]

    def _shrink(val: list[T]) -> Iterator[list[T]]:
        if not _contains(val):
            return
        for start, end in _chunk_removals(len(val), min_size):
            yield val[:start] + val[end:]
        for i, item in enumerate(val):
            for shrunk in elem.shrink(item):
                yield [*val[:i], shrunk, *val[i + 1 :]]

    return Gen(sample=_sample, shrink=_shrink, contains=_contains)


def fixed_dict(fields: dict[str, Gen[Any]]) -> Gen[dict[str, Any]]:
    keys = tuple(fields.keys())
    key_set = frozenset(keys)

    def _contains(val: Any) -> bool:
        if not isinstance(val, dict) or set(val.keys()) != key_set:
            return False
        for k in keys:
            chk = fields[k].contains
            if chk is not None and not chk(val[k]):
                return False
        return True

    def _sample(rng: random.Random) -> dict[str, Any]:
        return {k: fields[k].sample(rng) for k in keys}

    def _shrink(val: dict[str, Any]) -> Iterator[dict[str, Any]]:
        if not _contains(val):
            return
        for k in keys:
            for shrunk in fields[k].shrink(val[k]):
                yield {**val, k: shrunk}

    return Gen(sample=_sample, shrink=_shrink, contains=_contains)


# ---------------------------------------------------------------------------
# Property checking & greedy shrinking
# ---------------------------------------------------------------------------

def _clone_input(value: Any) -> Any:
    """Copy standard mutable containers to isolate callbacks without altering object identities."""
    t = type(value)
    if t is list:
        return [_clone_input(x) for x in value]
    if t is dict:
        return {k: _clone_input(v) for k, v in value.items()}
    if t is set:
        return {_clone_input(x) for x in value}
    if t is bytearray:
        return bytearray(value)
    if t is tuple:
        return tuple(_clone_input(x) for x in value)
    return value


def _eval_prop[T](prop: Callable[[T], Any], value: T) -> str | None:
    """Return error string if `prop(value)` fails (False or exception), else None."""
    arg = _clone_input(value)
    try:
        res = prop(arg)
    except AssertionError as exc:
        return f"AssertionError: {exc}" if str(exc) else "AssertionError"
    except Exception as exc:  # noqa: BLE001 - property falsification captures any crash
        return f"{type(exc).__name__}: {exc}"
    if res is False:
        return "property returned False"
    return None


def _shrink_value[T](
    value: T,
    initial_err: str,
    gen: Gen[T],
    prop: Callable[[T], Any],
    max_steps: int,
) -> tuple[T, str, int]:
    """Deterministically shrink a failing value down to a local minimum."""
    best, best_err, steps = value, initial_err, 0
    tried: set[str] = {_dedup_key(value)}
    while steps < max_steps:
        improved = False
        for cand in gen.shrink(best):
            if steps >= max_steps:
                break
            k = _dedup_key(cand)
            if k in tried:
                continue
            tried.add(k)
            steps += 1
            err = _eval_prop(prop, cand)
            if err is not None:
                best, best_err = cand, err
                improved = True
                break
        if not improved:
            break
    return best, best_err, steps


def check_property[T](
    name: str,
    gen: Gen[T],
    prop: Callable[[T], Any],
    *,
    seed: int = 0,
    examples: int = 60,
    max_shrink_steps: int = 200,
    explicit: Sequence[T] = (),
) -> PropertyReport:
    """Run every `explicit` input, then `examples` seeded ones, against `prop`, shrinking any first failure.

    `explicit` is for states random sampling is unlikely to reach. They must lie in `gen`'s domain to shrink.
    """
    rng = random.Random(seed)
    total = len(explicit) + max(0, examples)
    for idx in range(total):
        sample = explicit[idx] if idx < len(explicit) else gen.sample(rng)
        err = _eval_prop(prop, sample)
        if err is not None:
            minimal, min_err, shrink_steps = _shrink_value(sample, err, gen, prop, max_shrink_steps)
            token = encode_replay(name, seed, minimal)
            return PropertyReport(
                name=name,
                seed=seed,
                examples_run=idx + 1,
                passed=False,
                failure=PropertyFailure(
                    name=name,
                    seed=seed,
                    example_index=idx,
                    original=sample,
                    minimal=minimal,
                    shrink_steps=shrink_steps,
                    error=min_err,
                    replay_token=token,
                ),
            )
    return PropertyReport(name=name, seed=seed, examples_run=total, passed=True)


# ---------------------------------------------------------------------------
# Stateful model checking & action-sequence shrinking
# ---------------------------------------------------------------------------

def _run_sequence[S: StateMachine](
    machine_factory: Callable[[], S],
    rule_map: dict[str, Rule[S]],
    steps: Sequence[Step],
) -> tuple[bool, str | None]:
    """Replay `steps` on a fresh machine. Returns `(valid_trace, failure_error_or_None)`."""
    machine = machine_factory()
    try:
        machine.check_invariants()
    except Exception as exc:  # noqa: BLE001
        return True, f"init: {type(exc).__name__}: {exc}"
    for i, st in enumerate(steps):
        rule = rule_map.get(st.rule)
        if rule is None:
            return False, None
        if rule.guard is not None and not rule.guard(machine):
            return False, None
        try:
            rule.apply(machine, _clone_input(st.arg))
            machine.check_invariants()
        except Exception as exc:  # noqa: BLE001
            return True, f"step {i} ({st.rule}): {type(exc).__name__}: {exc}"
    return True, None


def _shrink_step_candidates(steps: tuple[Step, ...], rule_map: dict[str, Rule[Any]]) -> Iterator[tuple[Step, ...]]:
    """Yield smaller candidate step sequences: chunk drops first, then argument shrinks."""
    for start, end in _chunk_removals(len(steps), min_size=0):
        yield steps[:start] + steps[end:]
    for i, st in enumerate(steps):
        rule = rule_map.get(st.rule)
        if rule is None:
            continue
        for shrunk_arg in rule.arg_gen.shrink(st.arg):
            yield (*steps[:i], Step(st.rule, shrunk_arg), *steps[i + 1 :])


def _shrink_sequence[S: StateMachine](
    steps: tuple[Step, ...],
    initial_err: str,
    machine_factory: Callable[[], S],
    rule_map: dict[str, Rule[S]],
    max_steps: int,
) -> tuple[tuple[Step, ...], str, int]:
    """Delta-debug a failing action sequence down to the shortest reproducing trace."""
    best, best_err, count = steps, initial_err, 0
    tried: set[str] = {_dedup_key([s.to_json() for s in steps])}
    while count < max_steps:
        improved = False
        for cand in _shrink_step_candidates(best, rule_map):
            if count >= max_steps:
                break
            k = _dedup_key([s.to_json() for s in cand])
            if k in tried:
                continue
            tried.add(k)
            count += 1
            valid, err = _run_sequence(machine_factory, rule_map, cand)
            if valid and err is not None:
                best, best_err = cand, err
                improved = True
                break
        if not improved:
            break
    return best, best_err, count


def replay_state_machine[S: StateMachine](
    machine_factory: Callable[[], S],
    rules: Sequence[Rule[S]],
    steps: Sequence[Step],
) -> str | None:
    """Replay a recorded step sequence and return the error message or None if passing."""
    rule_map = {r.name: r for r in rules}
    valid, err = _run_sequence(machine_factory, rule_map, steps)
    if not valid:
        return "invalid trace (guard violated or unknown rule)"
    return err


def _run_random_trial[S: StateMachine](
    machine_factory: Callable[[], S],
    rules: Sequence[Rule[S]],
    rng: random.Random,
    max_steps: int,
) -> tuple[tuple[Step, ...], str | None]:
    """Execute one random trace up to `max_steps`, stopping at the first invariant violation."""
    machine = machine_factory()
    try:
        machine.check_invariants()
    except Exception as exc:  # noqa: BLE001
        return (), f"init: {type(exc).__name__}: {exc}"
    trace: list[Step] = []
    for i in range(max_steps):
        eligible = [r for r in rules if r.guard is None or r.guard(machine)]
        if not eligible:
            break
        rule = rng.choice(eligible)
        arg = rule.arg_gen.sample(rng)
        trace.append(Step(rule.name, arg))
        try:
            rule.apply(machine, _clone_input(arg))
            machine.check_invariants()
        except Exception as exc:  # noqa: BLE001
            return tuple(trace), f"step {i} ({rule.name}): {type(exc).__name__}: {exc}"
    return tuple(trace), None


def check_state_machine[S: StateMachine](
    name: str,
    machine_factory: Callable[[], S],
    rules: Sequence[Rule[S]],
    *,
    seed: int = 0,
    trials: int = 20,
    max_steps: int = 16,
    max_shrink_steps: int = 250,
    explicit: Sequence[Sequence[Step]] = (),
) -> StateMachineReport:
    """Run every `explicit` trace, then `trials` seeded random ones, shrinking any failure."""
    rng = random.Random(seed)
    rule_map = {r.name: r for r in rules}
    total = len(explicit) + max(0, trials)
    for trial in range(total):
        if trial < len(explicit):
            trace = tuple(explicit[trial])
            valid, err = _run_sequence(machine_factory, rule_map, trace)
            if not valid:
                raise ValueError(f"explicit trace {trial} for {name!r} is invalid (guard violated or unknown rule)")
        else:
            trace, err = _run_random_trial(machine_factory, rules, rng, max_steps)
        if err is not None:
            minimal, min_err, shrink_steps = _shrink_sequence(
                trace, err, machine_factory, rule_map, max_shrink_steps,
            )
            token = encode_replay(name, seed, [s.to_json() for s in minimal])
            return StateMachineReport(
                name=name,
                seed=seed,
                trials_run=trial + 1,
                passed=False,
                failure=StateMachineFailure(
                    name=name,
                    seed=seed,
                    trial_index=trial,
                    original_steps=trace,
                    minimal_steps=minimal,
                    shrink_steps=shrink_steps,
                    error=min_err,
                    replay_token=token,
                ),
            )
    return StateMachineReport(name=name, seed=seed, trials_run=total, passed=True)
