"""Profile a background --uitest app in an isolated tryout mirror on the test Mac only."""

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

# Use the installed SDK's struct layout. macOS accounts for the app process here,
# excluding the separate WebContent, GPU and backend processes.
METER = r"""
#include <libproc.h>
#include <stdio.h>
#include <stdlib.h>
#include <mach/mach_time.h>
int main(int argc, char **argv) {
    struct rusage_info_v6 r = {0};
    mach_timebase_info_data_t tb;
    if (argc != 2 || mach_timebase_info(&tb) ||
        proc_pid_rusage(atoi(argv[1]), RUSAGE_INFO_V6, (rusage_info_t *)&r)) return 1;
    printf("%.6f %llu %llu %llu\n", (r.ri_user_time+r.ri_system_time)*(double)tb.numer/tb.denom/1e6,
           r.ri_energy_nj, r.ri_phys_footprint, r.ri_interrupt_wkups);
}
"""


def report(label, data):
    print(json.dumps({"phase": label, **data}), flush=True)


def timings(values):
    ordered = sorted(values)
    return {
        "n": len(values),
        **{
            f"p{q}": round(ordered[math.ceil(len(values) * q / 100) - 1], 3)
            for q in (50, 95, 99)
        },
        "max": round(max(values), 3),
    }


def sample(meter, pid):
    values = subprocess.check_output([str(meter), str(pid)], text=True).split()
    return (time.monotonic(), *map(float, values))


def resources(before, after):
    elapsed, cpu, energy, _, wakes = (y - x for x, y in zip(before, after))
    return {
        "duration_s": round(elapsed, 3),
        "cpu_ms": round(cpu, 2),
        "cpu_pct": round(cpu / elapsed / 10, 2),
        "energy_mJ": round(energy / 1e6, 2) if energy > 0 else None,
        "footprint_MiB": round(after[3] / 1048576, 1),
        "interrupt_wakeups": int(wakes),
    }


def compare_layout(session, js):
    """Compare eager and deferred rows in the same WKWebView, in both orders."""
    js("""(() => {
      const pucks = Array.from({length:200}, (_,i) => ({
        name:"project-"+i, project:"example/app", path:"/w/"+i,
        state:"working", why:"running tests", step:"ci_green", step_index:1,
        steps:["mr_open","ci_green","merge"], moves:[],
        agent:{state:"working",type:"claude",tool:"Bash",input:"make test",since:1700000000000},
        mr:{iid:i+1,ref:"!"+(i+1),title:"Work "+i,pipeline:"running",state:"opened"}
      }));
      // Isolate the last, synthetic phase from fixture stream refreshes.
      const update = mc.update.bind(mc), production = longList;
      let rev = 0;
      mc.update = mc.heartbeat = () => {};
      window.trial = defer => {
        const main = document.getElementById("main");
        const samples = {filter:[], scroll:[]};
        window.layoutResult = null;
        const frame = () => new Promise(resolve => requestAnimationFrame(() => resolve(performance.now())));
        (async () => {
          // Start with fresh row identities for both modes. Disable both content
          // visibility and lazy construction for the eager control.
          longList = defer ? production : () => false;
          main.firstElementChild?._observer?.disconnect();
          main.replaceChildren();
          ui.q = "";
          update({ts:Date.now()/1000,rev:"layout:" + ++rev,pucks:structuredClone(pucks)});
          main.scrollTop = 0;
          await frame();
          if (main.querySelectorAll("article.lrow").length !== pucks.length ||
              !!main.querySelector("article.lrow:empty") !== defer) throw Error("layout mode");
          for (const op of ["filter","scroll"]) {
            for (let i=0;i<30;i++) {
              const start = await frame();
              if (op === "filter") {
                setSearch(i%2 ? "" : "project-195");
              } else main.scrollTop = 80*(i+1);
              const end = await frame();
              const expected = op === "filter" && !(i%2) ? 1 : 200;
              if (main.querySelectorAll("article.lrow").length !== expected ||
                  main.querySelector("article.lrow .t b")?.textContent !== (expected === 1 ? "Work 195" : "Work 0") ||
                  (op === "scroll" && Math.abs(main.scrollTop-80*(i+1))>1)) throw Error(op);
              samples[op].push(end-start);
            }
          }
          window.layoutResult = samples;
        })().catch(e => { window.layoutResult = {error:String(e)} }).finally(() => { longList = production });
        return true;
      };
      return true;
    })()""")
    for defer in (True, False, False, True):
        js(f"trial({json.dumps(defer)})")
        result = session.wait_for("dashboard", "window.layoutResult", timeout=45)
        assert "error" not in result, result
        report(
            "layout",
            {
                "deferred": defer,
                **{key: timings(values) for key, values in result.items()},
            },
        )


def measure_stream(session, meter, js, seconds):
    """Keep the cost of new fixture suggestions out of the steady-state sample."""
    def window(phase):
        start = js("({...ticks.calls})")
        before = sample(meter, session.proc.pid)
        time.sleep(seconds)
        usage = resources(before, sample(meter, session.proc.pid))
        end = js("ticks.calls")
        calls = {key: end[key] - value for key, value in start.items()}
        report(phase, {**usage, "bridge_calls": calls})

    window("background")
    # At launch each new batch of suggestions changes the board. Two consecutive
    # real heartbeats establish that we have stopped receiving those changes.
    session.wait_for("dashboard", "ticks.quiet >= 2", interval=1, timeout=240)
    window("idle")


def profile(session, meter, *, idle_seconds):
    def elapsed_ms():
        return round(1000 * (time.monotonic() - session.started), 1)

    launch_ms = elapsed_ms()
    session.wait_for("dashboard", "!!window.mc", timeout=60)
    web_ms = elapsed_ms()
    session.wait_for("dashboard", "window.mc && ui.raw?.pucks.length >= 40", timeout=60)
    rows_ms = elapsed_ms()
    assert session.action("floor", to="center")["ok"]
    session.wait_for("dashboard", "document.getElementById('main').clientWidth > 0")

    def js(expr):
        result = session.eval("dashboard", expr)
        assert result["ok"], result.get("error")
        return result.get("result")

    count = js("(ui.view='list', render(), ui.raw.pucks.length)")
    report(
        "launch",
        {
            "rows": count,
            "to_socket_ms": launch_ms,
            "to_web_ms": web_ms,
            "to_rows_ms": rows_ms,
            "to_list_ms": elapsed_ms(),
        },
    )
    time.sleep(6)
    pid = session.proc.pid
    js("""(() => {
      window.ticks = {calls: {update: 0, heartbeat: 0}, quiet: 0};
      let receiving = false;
      for (const key of ['update','heartbeat']) if (typeof mc[key] === 'function') {
        const send = mc[key];
        mc[key] = data => {
          // Older dashboards delegate heartbeat to update. Only the outer call crossed the bridge.
          if (receiving) return send.call(mc, data);
          const start = performance.now();
          receiving = true;
          let result;
          try { result = send.call(mc, data); } finally { receiving = false; }
          ticks.calls[key]++;
          ticks.quiet = key === 'heartbeat' ? ticks.quiet + 1 : 0;
          // Sample the state this tick applied before a live stream update can
          // replace it between returning to Swift and the next socket query.
          if (data.ts >= 2000000000) ticks.last = {
            ts:data.ts, ms:performance.now()-start, applied:ui.raw.ts, count:ui.raw.pucks.length, key, data
          };
          return result;
        };
      }
      return true;
    })()""")
    measure_stream(session, meter, js, idle_seconds)
    native, web, wall = [], [], []
    before = sample(meter, pid)
    for i in range(60):
        start = time.monotonic()
        ts = 2000000000 + i
        result = session.action("heartbeat", ts=ts)
        assert result["ok"], result
        tick = js("ticks.last && [ticks.last.ts, ticks.last.ms, ticks.last.applied, ticks.last.count]")
        assert tick and tick[0] == tick[2] == ts and tick[3] == count, tick
        wall.append(1000 * (time.monotonic() - start))
        native.append(result["ms"])
        web.append(tick[1])
    report(
        "heartbeats",
        {
            **resources(before, sample(meter, pid)),
            "handler_ms": timings(native),
            "web_ms": timings(web),
            "rpc_roundtrip_ms": timings(wall),
            "bridge": js("ticks.last.key"),
            "json_bytes": js(
                "new TextEncoder().encode(JSON.stringify(ticks.last.data)).length"
            ),
        },
    )
    compare_layout(session, js)
    state = session.state()
    assert not any(state["webErrors"].values()), "WebView errors"


def run(idle_seconds):
    import tryout
    import uitest

    class TimedSession(uitest.UITestSession):
        def _launch(self, *args):
            self.started = time.monotonic()
            return super()._launch(*args)

    locks = Path.home() / ".greenlight-tryout" / "locks"
    with tempfile.TemporaryDirectory() as tmp:
        meter = Path(tmp) / "meter"
        with tryout.acquire_slot(locks / "cpu", wait_secs=1800, label=ROOT.name):
            subprocess.run(
                ["xcrun", "clang", "-x", "c", "-", "-o", str(meter)],
                input=METER,
                text=True,
                check=True,
            )
            binary = uitest.build_test_binary()
        with (
            tryout.acquire_slot(locks / "gui", wait_secs=1800, label=ROOT.name),
            TimedSession(
                fixture="scale", binary=binary, timeout=60, record_trace=False
            ) as session,
        ):
            profile(session, meter, idle_seconds=idle_seconds)


def remote(host, idle_seconds):
    import tryout

    target = tryout.validate_host(host)
    if target == "local":
        sys.exit("Specify a remote test Mac")
    mirror = tryout.sync_to_remote(target, ROOT, f"gl-perf-{time.time_ns()}")
    if not mirror.get("ok") or not mirror.get("complete"):
        sys.exit("Incomplete tryout mirror")
    path = shlex.quote(mirror["remote_path"])
    cmd = f"{tryout.REMOTE_PATH_EXPORT}cd {path} && caffeinate -i uv run --no-project python tests/perf_native.py"
    cmd += f" --idle-seconds {idle_seconds:d}"
    result = tryout._ssh_run(target, cmd, timeout=4440 + 2 * idle_seconds)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="sync and run on this test Mac")
    parser.add_argument("--idle-seconds", type=int, default=12, help="seconds per background and settled sample (default 12)")
    args = parser.parse_args()
    if args.idle_seconds < 1:
        parser.error("--idle-seconds must be positive")
    if args.host:
        sys.exit(remote(args.host, args.idle_seconds))
    if (
        sys.platform != "darwin"
        or ROOT.parent != Path.home() / ".greenlight-tryout" / "mirrors"
    ):
        sys.exit("Run in a test Mac tryout mirror")
    with tempfile.TemporaryDirectory() as home:
        os.environ["GREENLIGHT_HOME"] = home
        run(args.idle_seconds)
