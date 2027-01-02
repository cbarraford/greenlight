// Headless checks for stage.html, voice mode's card: each kind renders as text only, and Chief's own HTML can't run script.
//   NODE_PATH=…/node_modules node tests/test_stage.cjs
const assert = require("assert");
const { launchBrowser, ENGINE, chromium, browserPath } = require("./js_harness.cjs");
(async () => {
  const b = await launchBrowser(); const p = await b.newPage();
  await p.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
  assert.match(await p.textContent("#s"), /Listening/);
  assert.notEqual(await p.$eval(".cursor", e => getComputedStyle(e).animationName), "none");  // the cursor blinks while listening
  await p.emulateMedia({ reducedMotion: "reduce" });
  assert.equal(await p.$eval(".cursor", e => getComputedStyle(e).animationName), "none");  // and stops under reduced motion
  assert.equal(await p.$eval("#s", e => getComputedStyle(e).animationName), "fade");  // content fades in instead of rising
  await p.emulateMedia({ reducedMotion: "no-preference" });
  await p.evaluate(() => stage.wait("One minute", "Scanning"));
  assert.equal(await p.$eval(".cursor", e => getComputedStyle(e).animationName), "none");  // thinking: a still cursor
  assert.equal(await p.$eval("h1", e => getComputedStyle(e).textTransform), "none");
  await p.evaluate(() => stage.spec({ title: "3 MRs ready", kind: "steps", eyebrow: "<i>ship</i>", stat: "", items: [{ label: "<b>x</b>", detail: "d" }, { label: "two", detail: "" }] }));
  assert.equal(await p.locator("ol.items.steps li").count(), 2);
  assert.equal(await p.locator("ol li b").first().textContent(), "<b>x</b>");  // text, never markup
  assert.equal(await p.textContent(".eyebrow"), "<i>ship</i>");
  await p.evaluate(() => stage.spec({ title: "t", kind: "bogus", items: [] }));
  assert.equal(await p.locator(".items").count(), 0);
  await p.evaluate(() => stage.spec({ title: "prototype fallback", kind: "constructor", items: [{ label: "safe" }] }));
  assert.equal(await p.locator("ul.items.list li b").textContent(), "safe");
  await p.evaluate(() => stage.spec({ title: "t", kind: "list", items: [{ label: "a", tone: "needs" }, { label: "b", tone: "bad" }, { label: "c", tone: "<x>" }] }));
  assert.deepEqual(await p.$$eval("ul.items li", ls => ls.map(l => l.querySelector("svg.tone")?.getAttribute("aria-label") ?? "")), ["Needs you", "Failed", ""]);
  await p.setViewportSize({ width: 420, height: 560 });
  await p.evaluate(() => stage.spec({ title: "t", kind: "list", items: [{ label: "workspace-" + "x".repeat(200), detail: "y".repeat(200) }] }));
  assert.ok(await p.$eval(".items li", e => e.scrollWidth <= e.clientWidth && e.getBoundingClientRect().right <= innerWidth), "a long unbroken name wraps inside the card");
  await p.setViewportSize({ width: 1280, height: 720 });
  await p.evaluate(() => stage.html('<h2 id="h">Hi</h2><script>parent.document.body.dataset.pwned=1</script><img src=x onerror="parent.document.body.dataset.pwned=2">'));
  await p.waitForTimeout(300);
  const f = p.frameLocator("iframe");
  assert.equal(await f.locator("#h").textContent(), "Hi");
  assert.equal(await p.evaluate(() => document.body.dataset.pwned), undefined);
  {  // and it opens no connection; on WebKit, a sandboxed CSP srcdoc control proves unstripped <link> does (headless Chromium makes no early connections)
    const net = require("net");
    const openDoor = () => new Promise((resolve, reject) => {
      const d = { hits: 0, srv: null };
      const srv = net.createServer(c => { d.hits++; c.on("error", () => {}); c.destroy(); });
      d.srv = srv;
      srv.once("error", reject).listen(0, "127.0.0.1", () => resolve(d));
    });
    const probe = u => `<LiNk\nREL='PreConnect' href='${u}'><svg><LINK rel=preconnect href='${u}'/></svg>`
      + `<iframe srcdoc="<link rel=preconnect href='${u}'>"></iframe>`
      + `<iframe srcdoc="&lt;link rel=preconnect href='${u}'&gt;"></iframe>`
      + `<svg><foreignObject><iframe srcdoc="&lt;link rel=preconnect href='${u}'&gt;"></iframe></foreignObject></svg>`
      + `<div id="dsd"><template shadowrootmode="open"><link rel="preconnect" href="${u}"><span id="sh">S</span></template></div>`
      + `<svg><template><link rel="preconnect" href="${u}"></template></svg>`
      + `<noscript><link rel="preconnect" href="${u}"></noscript>`
      + `<form><math><mtext></form><form><mglyph><style></math><link rel="preconnect" href="${u}">`
      + `<p id="said">Hi</p>`;
    const stageDoor = await openDoor();
    const plainDoor = ENGINE === "webkit" ? await openDoor() : null;
    let q = null;
    try {
      if (plainDoor) {
        q = await b.newPage();
        const csp = "default-src 'none'; style-src 'unsafe-inline'; img-src data:";
        const ctrl = `<meta http-equiv="Content-Security-Policy" content="${csp}"><link rel="preconnect" href="http://127.0.0.1:${plainDoor.srv.address().port}"><p>ctrl</p>`;
        await q.setContent(`<iframe sandbox="" srcdoc="${ctrl.replace(/"/g, "&quot;")}"></iframe>`);
      }
      await p.evaluate(h => stage.html(h), probe(`http://127.0.0.1:${stageDoor.srv.address().port}`));
      assert.equal(await f.locator("#said").textContent(), "Hi");
      assert.equal(await f.locator("link, iframe, frame, frameset").count(), 0);
      assert.deepEqual(await f.locator("#dsd").evaluate(d => [d.shadowRoot?.querySelector("#sh")?.textContent ?? "", d.shadowRoot?.querySelectorAll("link, iframe").length ?? -1]), ["S", 0]);
      if (plainDoor) {
        for (let i = 0; i < 100 && !plainDoor.hits; i++) await p.waitForTimeout(100);
        await p.waitForTimeout(1000);
        assert.ok(plainDoor.hits > 0, "the sandboxed CSP control connects on WebKit");
      }
      assert.equal(stageDoor.hits, 0, "Chief's own page connected");
      // Stripping <link> must not leak raw tag text or corrupt <style> strings, <link-*> custom elements, or SVG CDATA
      await p.evaluate(() => stage.html(
        `<!DOCTYPE html><html><head><link rel="stylesheet" href="http://127.0.0.1:1/x.css">`
        + `<style>p::after{content:"<LinkedIn>"}</style></head>`
        + `<body><p id="bio">Bio</p><link-card id="lc">Card</link-card><svg><text id="st"><![CDATA[<LinkedIn>]]></text></svg></body></html>`));
      assert.equal(await f.locator("link").count(), 0);
      assert.ok(!(await f.locator("body").innerText()).includes("<link"), "stripped <link> must not render as visible text");
      assert.equal(await f.locator("#bio").evaluate(e => getComputedStyle(e, "::after").content), '"<LinkedIn>"');
      assert.equal(await f.locator("link-card#lc").textContent(), "Card");
      assert.equal(await f.locator("#st").textContent(), "<LinkedIn>");
      // DOM-clobbering names on <form>/<img> must not break scrubbing or drop <head>/CSP/content (WebKit exposes Document named items)
      const u = `http://127.0.0.1:${stageDoor.srv.address().port}`;
      await p.evaluate(url => stage.html(
        `<form name="querySelectorAll"><link rel="preconnect" href="${url}"></form><p id="kept1">K1</p>`), u);
      const clobSrc = await p.getAttribute("#s iframe", "srcdoc");
      assert.ok(clobSrc.includes('http-equiv="Content-Security-Policy"') && clobSrc.includes('<p id="kept1">K1</p>') && !/<link\b/i.test(clobSrc),
        "form[name=querySelectorAll] must not break scrubbing or drop CSP/body");
      await p.evaluate(url => stage.html(
        `<form name="documentElement"><input name="outerHTML"><link rel="preconnect" href="${url}"></form>`
        + `<img name="documentElement"><p id="kept2">K2</p>`), u);
      assert.equal(await f.locator("#kept2").textContent(), "K2");
      assert.equal(await f.locator("link").count(), 0);
      assert.equal(await f.locator('meta[http-equiv="Content-Security-Policy"]').count(), 1);
      assert.equal(stageDoor.hits, 0, "DOM-clobbered page connected");
    } finally {
      await q?.close();
      stageDoor.srv.close();
      plainDoor?.srv.close();
    }
  }
  await p.evaluate(() => stage.chart({ chart: "bar", title: "CI runs", stacked: true, labels: ["Oct 20", "<i>x</i>"], note: "n",
    series: [{ name: "success", values: [44, 30], color: "green" }, { name: "failed", values: [31, "nope"], color: "red" }] }));
  assert.equal(await p.locator("svg.chart rect").count(), 4);
  assert.ok((await p.$eval('svg.chart rect[data-missing="1"]', r => +r.getAttribute("height"))) > 0, "missing stacked segment cap is visible");
  assert.deepEqual(await p.locator("svg.chart text.v").allTextContents(), ["75", "30 + ?"]);  // missing series value stays distinct from 0
  assert.match(await p.textContent(".legend"), /74 success.*31 \+ \? failed/);
  assert.equal(await p.locator("svg.chart i").count(), 0);  // labels are text
  // colours are tokens: green (success) is neutral, red keeps its one meaning (failed); no literal hex reaches the chart
  assert.deepEqual(await p.$$eval("svg.chart rect:not([data-missing])", rs => [...new Set(rs.map(r => r.getAttribute("fill")))]), ["var(--c2)", "var(--c-red)"]);  // success is done: neutral
  await p.evaluate(() => stage.chart({ chart: "line", labels: ["a", "b"], series: [1, 2, 3, 4, 5, 6].map(n => ({ name: "s" + n, values: [n, n] })) }));
  assert.deepEqual(await p.$$eval("svg.chart polyline", ls => ls.map(l => l.getAttribute("stroke"))),
    ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c-rest)", "var(--c-rest)"]);  // fixed order, never cycled
  await p.evaluate(() => stage.chart({ chart: "bar", title: "merged", labels: ["mon", "tue"], series: [{ name: "n", values: [3, 6] }] }));
  assert.equal(await p.locator(".bars .bar").count(), 2);  // one series: Ledger rows, not SVG
  assert.equal(await p.getAttribute(".bar:nth-child(2) .track i", "class"), "peak");
  assert.match(await p.textContent(".foot"), /total 9 · avg 4\.5 · peak tue/);
  await p.evaluate(() => stage.chart({ chart: "bar", title: "net", labels: ["mon", "tue"], series: [{ name: "n", values: [-3, 6] }] }));
  assert.deepEqual(await p.$$eval(".bar b", bs => bs.map(b => b.textContent)), ["-3", "6"]);  // below zero keeps its number
  assert.equal(await p.$eval(".bar .track i", e => e.style.width), "50%");  // its bar is as long as its size
  assert.match(await p.textContent(".foot"), /total 3 · avg 1\.5 · peak tue/);
  await p.evaluate(() => stage.chart({ chart: "bar", title: "net", labels: ["mon", "tue", "wed"], series: [{ name: "n", values: [-0, -0.04, -1.2] }] }));
  assert.deepEqual(await p.$$eval(".bar b", bs => bs.map(b => b.textContent)), ["0", "-0.04", "-1.2"]);  // never "-0", keeps small nonzero precision
  await p.evaluate(() => stage.chart({ chart: "line", labels: ["a", "b", "c"], series: [{ name: "x", values: [1, 3, 2] }] }));
  assert.equal(await p.locator("svg.chart polyline").count(), 1);
  // a crowded chart: no text runs into other text or under a bar, and the last column keeps its name
  const crowded = Array.from({ length: 30 }, (_, i) => i);
  for (const [w, labels, series, stacked] of [[700, crowded.map(i => "Dec " + (i + 1)), [crowded.map(i => 300 + i * 40)]],
    [420, crowded.map(i => "Dec " + (i + 1)), [crowded.map(i => 900 - i), crowded], true], [420, ["a-long-workspace-name", "another-long-name", "third-long-name", "last"], [[1, 2, 3, 4], [4, 3, 2, 1]]]]) {
    await p.setViewportSize({ width: w, height: 560 });
    await p.evaluate(o => stage.chart(o), { chart: "bar", stacked, title: "t", labels, series: series.map((values, i) => ({ name: "s" + i, values })) });
    assert.deepEqual(await p.$$eval("svg.chart", ([g]) => {
      const box = e => [e.firstChild?.textContent || e.tagName, e.getBoundingClientRect()], ts = [...g.querySelectorAll("text")].map(box), rs = [...g.querySelectorAll("rect")].map(box);
      const hit = ([, a], [, b]) => a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1;
      return ts.flatMap((t, i) => [...ts.slice(i + 1), ...rs].filter(o => hit(t, o)).map(o => t[0] + " over " + o[0]));
    }), []);
    assert.ok((await p.locator("svg.chart text").allTextContents()).includes(labels.at(-1)));
  }
  assert.ok((await p.locator("svg.chart title").allTextContents()).includes("a-long-workspace-name"));  // a cut name is whole on hover
  await p.setViewportSize({ width: 1280, height: 720 });
  // below zero: the number is the real one, and it's drawn on the other side of the zero line
  await p.evaluate(() => stage.chart({ chart: "bar", title: "net lines", labels: ["mon", "tue"], series: [{ name: "n", values: [3, -6] }] }));
  assert.deepEqual(await p.$$eval(".bars .bar b", bs => bs.map(b => b.textContent)), ["3", "-6"]);
  assert.match(await p.textContent(".foot"), /total -3 · avg -1\.5 · peak mon/);
  for (const chart of ["line", "bar"]) {
    await p.evaluate(chart => stage.chart({ chart, stacked: true, labels: ["a", "b", "c"], series: [{ name: "x", values: [4, -4, 2] }, { name: "y", values: [1, 1, 1] }] }), chart);
    const ys = await p.$$eval(chart === "line" ? "svg.chart circle" : "svg.chart rect", es => es.map(e => +(e.getAttribute("cy") ?? e.getAttribute("y")))), zero = await p.$eval("svg.chart line.axis:not([stroke-dasharray])", l => +l.getAttribute("y1"));
    assert.ok(ys.every(y => y >= 0 && y <= 640), chart + " stays inside: " + ys);
    if (chart === "line") assert.ok(ys[0] < zero && ys[1] > zero, "a point below zero sits below the line: " + [ys, zero]);
    else { assert.equal(ys.length, 6); assert.ok(ys[0] < zero && Math.abs(ys[2] - zero) < .01, "a bar below zero hangs from the line: " + [ys, zero]); }
  }
  await p.evaluate(() => stage.chart({ chart: "pie", labels: ["a", "b"], series: [{ values: [3, 1] }] }));
  assert.equal(await p.locator("svg.chart path").count(), 2);
  // #1308 & #1302: missing/null observations stay Unknown or a dotted gap (never coerced to 0), measured 0 stays 0,
  // and means average only over measured observations; line charts also support gaps, limit lines, pins and >40 points
  await p.evaluate(() => stage.chart({ chart: "bar", title: "CI latency", unit: "min", labels: ["Mon", "Tue", "Wed"], series: [{ name: "ci", values: [10, null, 0] }] }));
  assert.deepEqual(await p.$$eval(".bars .bar b", bs => bs.map(b => b.textContent)), ["10 min", "Unknown", "0 min"]);
  assert.equal(await p.locator(".bars .track.unknown").count(), 1);
  assert.match(await p.textContent(".foot"), /measured subtotal 10 min · avg 5 min \(2 of 3\) · peak Mon/);
  await p.evaluate(() => stage.chart({ chart: "bar", title: "Partial", partial: true, labels: ["a", "b"], series: [{ name: "x", values: [4, null] }] }));
  assert.match(await p.textContent(".foot"), /partial data/);
  // #1308 verification regressions: stacked bar missing vs zero, small nonzero precision, limitLabel collision, partial flag on small table/timeline, host-disambiguated links
  await p.evaluate(() => stage.chart({ chart: "bar", title: "Build vs Wait", stacked: true, labels: ["A", "B", "C", "D"],
    series: [{ name: "Build", values: [10, 10, 10, null] }, { name: "Wait", values: [10, null, 0, null] }] }));
  assert.deepEqual(await p.locator("svg.chart text.v").allTextContents(), ["20", "10 + ?", "10", "Unknown"]);
  assert.ok((await p.$eval('svg.chart rect[data-missing="1"]', r => +r.getAttribute("height"))) > 0);
  assert.equal(await p.locator('svg.chart line.gap[data-missing="1"]').count(), 1);
  assert.match(await p.textContent(".legend"), /30 \+ \? Build.*10 \+ \? Wait/);
  // #1308 round-2 regressions: dense 12-bar stacked missing cap contrast in light & dark at 480px,
  // 60-point line end label staying inside SVG bounds at 480px, numbered pin tooltip + key, and timeline 0m vs null
  await p.setViewportSize({ width: 480, height: 560 });
  for (const appearance of ["light", "dark"]) {
    await p.evaluate(app => {
      document.documentElement.dataset.appearance = app;
      stage.chart({
        chart: "bar", title: "Dense stack", stacked: true,
        labels: Array.from({ length: 12 }, (_, i) => "T" + (i + 1)),
        series: [
          { name: "Build", values: Array(12).fill(10) },
          { name: "Wait", values: Array.from({ length: 12 }, (_, i) => i === 3 ? null : 0) },
        ],
      });
    }, appearance);
    const capPaint = await p.evaluate(() => {
      const cap = document.querySelector('svg.chart rect.missing-cap[data-missing="1"]');
      const cs = getComputedStyle(cap), bg = getComputedStyle(document.body).backgroundColor;
      return { stroke: cs.stroke, fill: cs.fill, dash: cs.strokeDasharray, bg, h: +cap.getAttribute("height") };
    });
    assert.ok(capPaint.h >= 6, `dense missing cap has height in ${appearance}`);
    assert.notEqual(capPaint.stroke, capPaint.bg, `missing cap stroke must contrast with background in ${appearance}: ${JSON.stringify(capPaint)}`);
    assert.notEqual(capPaint.stroke, "none", `missing cap stroke must be painted in ${appearance}`);
    assert.notEqual(capPaint.dash, "none", `missing cap must be dashed in ${appearance}`);
  }
  await p.evaluate(() => { delete document.documentElement.dataset.appearance; });
  await p.evaluate(() => stage.chart({
    chart: "line", title: "Trend", unit: "min",
    labels: Array.from({ length: 60 }, (_, i) => "T" + (i + 1)),
    series: [{ name: "CI", values: Array.from({ length: 60 }, (_, i) => i === 59 ? 21 : 10 + (i % 7)) }],
    pins: [{ index: 2, label: "Runner offline" }],
  }));
  const lineEndCheck = await p.evaluate(() => {
    const svg = document.querySelector("svg.chart").getBoundingClientRect();
    const endLbl = [...document.querySelectorAll("svg.chart text.v")].at(-1).getBoundingClientRect();
    return { endRight: endLbl.right, svgRight: svg.right, winWidth: window.innerWidth, text: [...document.querySelectorAll("svg.chart text.v")].at(-1).textContent };
  });
  assert.equal(lineEndCheck.text, "21 min");
  assert.ok(lineEndCheck.endRight <= lineEndCheck.svgRight + 1 && lineEndCheck.endRight <= lineEndCheck.winWidth,
    `final line label must fit inside SVG and viewport at 480px: ${JSON.stringify(lineEndCheck)}`);
  assert.match(await p.textContent("svg.chart g.pin title"), /1: Runner offline/);
  assert.deepEqual(await p.locator("ol.pins li").allTextContents(), ["1Runner offline"]);
  // Flipped long-unit end label must clear a pin on the final point, and skipped/metadata/fallback pins stay numbered cleanly
  await p.evaluate(() => stage.chart({
    chart: "line", title: "Throughput", unit: "requests/second",
    labels: Array.from({ length: 60 }, (_, i) => "T" + (i + 1)),
    series: [{ name: "req", values: Array.from({ length: 60 }, (_, i) => i === 1 ? null : (i === 59 ? 123 : 50)) }],
    pins: [
      { index: 1, label: "On null" },
      { index: 99, label: "Out of range" },
      { index: 2, label: "Deploy", at: "14:02", detail: "v42" },
      { index: 59, label: "" },
    ],
  }));
  const flippedPinCheck = await p.evaluate(() => {
    const svg = document.querySelector("svg.chart").getBoundingClientRect();
    const endLbl = [...document.querySelectorAll("svg.chart text.v")].at(-1).getBoundingClientRect();
    const lastPin = [...document.querySelectorAll("svg.chart circle.pin-dot")].at(-1).getBoundingClientRect();
    return {
      endRight: endLbl.right, svgRight: svg.right,
      overlapsPin: endLbl.left < lastPin.right - 1 && lastPin.left < endLbl.right - 1 && endLbl.top < lastPin.bottom - 1 && lastPin.top < endLbl.bottom - 1,
    };
  });
  assert.ok(flippedPinCheck.endRight <= flippedPinCheck.svgRight + 1, "flipped end label stays inside SVG: " + JSON.stringify(flippedPinCheck));
  assert.equal(flippedPinCheck.overlapsPin, false, "flipped end label must not overlap final-point pin: " + JSON.stringify(flippedPinCheck));
  assert.deepEqual(await p.locator("svg.chart text.pin-num").allTextContents(), ["1", "2"]);
  assert.deepEqual(await p.locator("svg.chart g.pin title").allTextContents(), ["1: Deploy · 14:02 · v42", "2"]);
  assert.deepEqual(await p.locator("ol.pins li").allTextContents(), ["1Deploy14:02 · v42", "2T60"]);
  await p.evaluate(() => stage.spec({
    kind: "timeline", title: "Phases",
    items: [
      { label: "Build", duration_min: 18 },
      { label: "Review", duration_min: 47 },
      { label: "Instant", duration_min: 0 },
      { label: "Unknown", duration_min: null },
    ],
  }));
  assert.deepEqual(await p.locator("ol.timeline time").allTextContents(), ["18m", "47m", "0s", ""]);
  assert.equal(await p.locator(".phases i").count(), 2, "zero and null durations do not create phantom phase segments");
  await p.setViewportSize({ width: 1280, height: 720 });
  await p.evaluate(() => stage.chart({ chart: "bar", title: "Tiny latency", unit: "min", labels: ["A", "B", "C", "D"], series: [{ name: "lat", values: [0.04, null, 0, 1.2e-10] }] }));
  assert.deepEqual(await p.$$eval(".bars .bar b", bs => bs.map(b => b.textContent)), ["0.04 min", "Unknown", "0 min", "1.2e-10 min"]);
  assert.match(await p.textContent(".foot"), /measured subtotal 0\.04 min · avg 0\.013 min \(3 of 4\) · peak A/);
  await p.setViewportSize({ width: 480, height: 560 });
  for (const [seriesVals, limit, pins] of [
    [[[10, null, 0]], 5, []],
    [[[10, null, 5]], 5, []],
    [[[10, null, 5.75]], 5.75, []],
    [[[10, -5]], -5, []],
    [[[7, null, null, null, null, null]], 7, []],
    [[[10, null, null, null, null, null], [1, 2, 3, 4, 5, 10]], 10, []],
    [[[999.9, null, null, null, null, null], [100, 200, 300, 400, 500, 999.9]], 999.9, []],
    [[[-123.4, null, null, null, null, null], [10, 20, 30, 40, 50, 100]], 100, []],
    [[[10, 2, 3, 4, 5, 4.6]], 5, [{ index: 5, label: "Spike" }]],
  ]) {
    await p.evaluate(({ seriesVals, lim, pins }) => stage.chart({ chart: "line", title: "SLO", unit: "min", limit: lim, limitLabel: "SLO target",
      labels: seriesVals[0].map((_, i) => String.fromCharCode(65 + i)),
      series: seriesVals.map((values, i) => ({ name: "s" + i, values })), pins }), { seriesVals, lim: limit, pins });
    const overlaps = await p.$$eval("svg.chart", ([g]) => {
      const box = e => [e.textContent, e.getBoundingClientRect()], ts = [...g.querySelectorAll("text")].map(box);
      const hit = ([, a], [, b]) => a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1;
      return ts.flatMap((t, i) => ts.slice(i + 1).filter(o => hit(t, o)).map(o => t[0] + " over " + o[0]));
    });
    assert.deepEqual(overlaps, [], "line limitLabel must not overlap guide or end label for " + JSON.stringify([seriesVals, limit]));
  }
  // #1308 verification regressions:
  // 1. 60-point descending line (60..1) in min with limit 60 and pin at index 0 at 480px (normal & more contrast):
  //    painted pin circle and pin number must never overlap the "60 min" guide text.
  for (const contrastMode of ["no-preference", "more"]) {
    await p.emulateMedia({ forcedColors: "none", contrast: contrastMode });
    await p.evaluate(() => stage.chart({
      chart: "line", title: "Descending 60", unit: "min", limit: 60, limitLabel: "SLO",
      labels: Array.from({ length: 60 }, (_, i) => `T${i + 1}`),
      series: [{ name: "CI", values: Array.from({ length: 60 }, (_, i) => 60 - i) }],
      pins: [{ index: 0, label: "Start", at: "00:00", detail: "cold cache" }],
    }));
    const pinGuideHits = await p.$$eval("svg.chart", ([g]) => {
      const hit = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
      const painted = c => {
        const r = c.getBoundingClientRect(), pad = (parseFloat(getComputedStyle(c).strokeWidth) || 0) / 2;
        return { left: r.left - pad, right: r.right + pad, top: r.top - pad, bottom: r.bottom + pad };
      };
      const guides = [...g.querySelectorAll("text")].filter(t => !t.classList.contains("v") && !t.classList.contains("pin-num") && /\bmin$/.test(t.textContent));
      const pins = [...g.querySelectorAll("circle.pin-dot")];
      const pinNums = [...g.querySelectorAll("text.pin-num")].map(t => t.textContent);
      const textHits = [...g.querySelectorAll("text")].flatMap((t, i, all) =>
        all.slice(i + 1).filter(o => hit(t.getBoundingClientRect(), o.getBoundingClientRect())).map(o => t.textContent + " over " + o.textContent));
      const circleHits = pins.flatMap(c => {
        const cr = painted(c);
        return guides.filter(t => hit(cr, t.getBoundingClientRect())).map(t => "pin-dot over " + t.textContent);
      });
      return { pinCount: pins.length, pinNums, guideTexts: guides.map(t => t.textContent), textHits, circleHits };
    });
    assert.equal(pinGuideHits.pinCount, 1, `pin circle rendered (${contrastMode}): ${JSON.stringify(pinGuideHits)}`);
    assert.deepEqual(pinGuideHits.pinNums, ["1"], `pin number rendered (${contrastMode}): ${JSON.stringify(pinGuideHits)}`);
    assert.ok(pinGuideHits.guideTexts.includes("60 min"), `top 60 min guide present (${contrastMode}): ${JSON.stringify(pinGuideHits)}`);
    assert.deepEqual(pinGuideHits.textHits, [], `no text overlap on descending 60-point pinned line (${contrastMode}): ${JSON.stringify(pinGuideHits)}`);
    assert.deepEqual(pinGuideHits.circleHits, [], `pin circle must not mask 60 min guide (${contrastMode}): ${JSON.stringify(pinGuideHits)}`);
  }
  await p.emulateMedia({ contrast: "no-preference" });
  // 1b. Reserving the guide gutter must not cause nearby pins (e.g. indices 20 and 23) to collide with each other or a second series end label.
  await p.evaluate(() => stage.chart({
    chart: "line", title: "Nearby pins", unit: "min", limit: 60,
    labels: Array.from({ length: 60 }, (_, i) => `T${i + 1}`),
    series: [
      { name: "CI", values: Array.from({ length: 60 }, (_, i) => i === 0 ? 60 : (i === 59 ? 1 : 40)) },
      { name: "Early", values: Array.from({ length: 60 }, (_, i) => i <= 21 ? 37 : null) },
    ],
    pins: [{ index: 0, label: "Start" }, { index: 20, label: "A" }, { index: 23, label: "B" }],
  }));
  const nearbyPins = await p.$$eval("svg.chart", ([g]) => {
    const hit = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
    const painted = c => {
      const r = c.getBoundingClientRect(), pad = (parseFloat(getComputedStyle(c).strokeWidth) || 0) / 2;
      return { left: r.left - pad, right: r.right + pad, top: r.top - pad, bottom: r.bottom + pad };
    };
    const boxes = [...g.querySelectorAll("circle.pin-dot")].map(painted);
    const ends = [...g.querySelectorAll("text.v")];
    const pinHits = boxes.flatMap((a, i) => boxes.slice(i + 1).flatMap((b, j) => hit(a, b) ? [`${i + 1} over ${i + 2 + j}`] : []));
    const endHits = boxes.flatMap((a, i) => ends.filter(t => hit(a, t.getBoundingClientRect())).map(t => `pin ${i + 1} over ${t.textContent}`));
    return { count: boxes.length, pinNums: [...g.querySelectorAll("text.pin-num")].map(t => t.textContent), pinHits, endHits };
  });
  assert.equal(nearbyPins.count, 3, "all 3 pins rendered: " + JSON.stringify(nearbyPins));
  assert.deepEqual(nearbyPins.pinNums, ["1", "2", "3"]);
  assert.deepEqual(nearbyPins.pinHits, [], "nearby pins must not overlap after guide gutter reservation: " + JSON.stringify(nearbyPins));
  assert.deepEqual(nearbyPins.endHits, [], "staggered pins must not overlap series end labels: " + JSON.stringify(nearbyPins));
  // 1c. Reserving the guide gutter with a wide unit must not cause two series end labels to overlap.
  await p.evaluate(() => stage.chart({
    chart: "line", title: "Wide-unit multi-series", unit: "milliseconds", max: 60,
    labels: Array.from({ length: 60 }, (_, i) => `T${i + 1}`),
    series: [
      { name: "S1", values: Array.from({ length: 60 }, (_, i) => i === 0 ? 60 : (i <= 36 ? 40 : null)) },
      { name: "S2", values: Array.from({ length: 60 }, (_, i) => 40) },
    ],
    pins: [{ index: 0, label: "Start" }],
  }));
  const wideEndHits = await p.$$eval("svg.chart", ([g]) => {
    const hit = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
    const ends = [...g.querySelectorAll("text.v")];
    return {
      count: ends.length,
      hits: ends.flatMap((a, i) => ends.slice(i + 1).flatMap((b, j) => hit(a.getBoundingClientRect(), b.getBoundingClientRect()) ? [`${i} over ${i + 1 + j}`] : [])),
    };
  });
  assert.equal(wideEndHits.count, 2, "both series end labels rendered: " + JSON.stringify(wideEndHits));
  assert.deepEqual(wideEndHits.hits, [], "series end labels must not overlap after guide gutter reservation: " + JSON.stringify(wideEndHits));
  // 2. All-zero/null and all-null line charts without explicit bounds must hide floor-derived 5e-10 / 1e-9 guides.
  for (const vals of [[0, null, 0], [null, null, null]]) {
    await p.evaluate(values => stage.chart({
      chart: "line", title: "Zero/null", unit: "min",
      labels: ["A", "B", "C"],
      series: [{ name: "CI", values }],
    }), vals);
    const texts = await p.$$eval("svg.chart text", ts => ts.map(t => t.textContent));
    assert.equal(texts.some(t => /e-10|e-9/i.test(t)), false, `floor-derived guide hidden for ${JSON.stringify(vals)}: ${JSON.stringify(texts)}`);
  }
  // 3. Dense 12-bar stacked & grouped charts with unit "seconds" at width 480 in light & dark:
  //    guide text ("5 seconds", "10 seconds") must not overlap painted bars or missing caps.
  for (const stacked of [true, false]) for (const appearance of ["light", "dark"]) {
    await p.evaluate(({ app, stacked }) => {
      document.documentElement.dataset.appearance = app;
      stage.chart({
        chart: "bar", title: "Dense seconds", stacked, unit: "seconds",
        labels: Array.from({ length: 12 }, (_, i) => `T${i + 1}`),
        series: [
          { name: "Build", values: [10, null, 0, 10, null, 0, 10, null, 0, 10, null, 0] },
          { name: "Review", values: [null, 4, 0, null, 4, 0, null, 4, 0, null, 4, 0] },
        ],
      });
    }, { app: appearance, stacked });
    const stackCheck = await p.$$eval("svg.chart", ([g]) => {
      const hit = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
      const paintedRect = r => {
        const b = r.getBoundingClientRect(), pad = (parseFloat(getComputedStyle(r).strokeWidth) || 0) / 2;
        return { left: b.left - pad, right: b.right + pad, top: b.top - pad, bottom: b.bottom + pad };
      };
      const ts = [...g.querySelectorAll("text")].map(e => [e.textContent, e.getBoundingClientRect()]);
      const rs = [...g.querySelectorAll("rect")].map(r => [r.classList.contains("missing-cap") ? "missing-cap" : "bar", paintedRect(r)]);
      const textHits = ts.flatMap((t, i) => ts.slice(i + 1).filter(o => hit(t[1], o[1])).map(o => `${t[0]} over ${o[0]}`));
      const rectHits = ts.flatMap(t => rs.filter(r => hit(t[1], r[1])).map(r => `${t[0]} over ${r[0]}`));
      return {
        guides: ts.map(([txt]) => txt).filter(txt => txt.includes("seconds")),
        bars: g.querySelectorAll("rect:not(.missing-cap)").length,
        caps: g.querySelectorAll('rect.missing-cap[data-missing="1"]').length,
        textHits,
        rectHits,
      };
    });
    assert.ok(stackCheck.guides.includes("5 seconds") && stackCheck.guides.includes("10 seconds"),
      `unit guides present (${stacked ? "stacked" : "grouped"} ${appearance}): ${JSON.stringify(stackCheck)}`);
    assert.ok(stackCheck.bars > 0, `bars painted (${stacked ? "stacked" : "grouped"} ${appearance}): ${JSON.stringify(stackCheck)}`);
    if (stacked) assert.ok(stackCheck.caps > 0, `missing caps painted in ${appearance}: ${JSON.stringify(stackCheck)}`);
    assert.deepEqual(stackCheck.textHits, [], `no text overlap in dense seconds (${stacked ? "stacked" : "grouped"} ${appearance}): ${JSON.stringify(stackCheck)}`);
    assert.deepEqual(stackCheck.rectHits, [], `guide text must not overlap painted bars or caps (${stacked ? "stacked" : "grouped"} ${appearance}): ${JSON.stringify(stackCheck)}`);
  }
  await p.evaluate(() => { delete document.documentElement.dataset.appearance; });
  // 3b. Noted single-series bar chart keeps computed coverage/mean alongside note,
  //     and 480px stacked bar with unit preserves unit in labels, legend and aria-label even when guides are absent (#1308).
  await p.evaluate(() => stage.chart({
    chart: "bar", title: "CI", unit: "min",
    labels: ["Mon", "Tue", "Wed"],
    series: [{ name: "ci", values: [10, null, 0] }],
    note: "Runner outage Tuesday",
  }));
  const notedFoot = await p.textContent(".foot") || "";
  assert.ok(notedFoot.includes("measured subtotal 10 min") && notedFoot.includes("avg 5 min (2 of 3)") && notedFoot.includes("Runner outage Tuesday"),
    `noted bar chart must preserve summary alongside note: ${notedFoot}`);
  await p.evaluate(() => stage.chart({
    chart: "bar", title: "series", stacked: true, unit: "seconds",
    labels: ["Mon", "Tue", "Wed"],
    series: [
      { name: "Build", values: [10, null, 0] },
      { name: "Review", values: [null, 4, 0] },
    ],
  }));
  const unitStack = await p.evaluate(() => {
    const g = document.querySelector("svg.chart");
    const vals = [...g.querySelectorAll("text.v")].map(e => e.textContent);
    const legend = document.querySelector(".legend")?.textContent || "";
    const aria = g.getAttribute("aria-label") || "";
    const box = e => [e.textContent || e.tagName, e.getBoundingClientRect()];
    const ts = [...g.querySelectorAll("text")].map(box);
    const rs = [...g.querySelectorAll("rect")].map(box);
    const hit = ([, a], [, b]) => a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1;
    const collisions = ts.flatMap((t, i) => [...ts.slice(i + 1), ...rs].filter(o => hit(t, o)).map(o => t[0] + " over " + o[0]));
    return { vals, legend, aria, collisions };
  });
  assert.deepEqual(unitStack.vals, ["10 seconds + ?", "4 seconds + ?", "0 seconds"],
    `stacked bar labels preserve unit when guides are absent: ${JSON.stringify(unitStack)}`);
  assert.ok(unitStack.legend.includes("10 seconds + ? Build") && unitStack.legend.includes("4 seconds + ? Review"),
    `stacked bar legend preserves unit: ${unitStack.legend}`);
  assert.ok(unitStack.aria.includes("seconds"), `stacked bar aria-label preserves unit: ${unitStack.aria}`);
  assert.deepEqual(unitStack.collisions, [], `no text/bar collisions on 480px stacked unit bar: ${JSON.stringify(unitStack.collisions)}`);
  const stackedFoot = await p.textContent(".foot") || "";
  assert.ok(stackedFoot.includes("Build: measured subtotal 10 seconds · avg 5 seconds (2 of 3)") && stackedFoot.includes("Review: measured subtotal 4 seconds · avg 2 seconds (2 of 3)"),
    `stacked bar footer preserves per-series coverage and mean: ${stackedFoot}`);
  await p.evaluate(() => stage.chart({
    chart: "bar", title: "series", stacked: true, unit: "seconds",
    labels: ["Mon", "Tue", "Wed"],
    series: [
      { name: "Build", values: [10, null, 0] },
      { name: "Review", values: [null, 4, 0] },
    ],
    note: "Runner maintenance",
  }));
  const multiNotedFoot = await p.textContent(".foot") || "";
  assert.ok(multiNotedFoot.includes("Build: measured subtotal 10 seconds · avg 5 seconds (2 of 3)") && multiNotedFoot.includes("Runner maintenance"),
    `multi-series noted chart preserves per-series summary alongside note: ${multiNotedFoot}`);
  // 4. Line chart aria-label must identify a missing final bucket as Unknown (never silently announcing a prior value as latest)
  //    and qualify any last measured value by date and series across single-series, unnamed, multi-series, all-null, and history Back.
  await p.evaluate(() => stage.chart({
    chart: "line", title: "Queue", unit: "min",
    labels: ["Mon", "Tue", "Wed"],
    series: [{ name: "Queue", values: [10, 0, null] }],
  }));
  await p.evaluate(() => stage.spec({ kind: "list", title: "Other", items: [{ label: "x" }] }));
  await p.locator("#hist [data-go=back]").click();
  const singleAria = await p.getAttribute("svg.chart", "aria-label") || "";
  assert.ok(!singleAria.includes("latest 0 min"), `must not announce stale Tuesday as latest: ${singleAria}`);
  assert.ok(singleAria.includes("latest Wed Unknown"), `final missing bucket must be Unknown: ${singleAria}`);
  assert.ok(singleAria.includes("last measured Queue Tue 0 min"), `last measured must name series and date: ${singleAria}`);
  await p.evaluate(() => stage.chart({
    chart: "line", title: "Queue", unit: "min",
    labels: ["Mon", "", "Wed"],
    series: [{ values: [10, 0, null] }],
  }));
  const unnamedAria = await p.getAttribute("svg.chart", "aria-label") || "";
  assert.ok(!unnamedAria.includes("latest 0 min"), `unnamed series must not announce stale latest: ${unnamedAria}`);
  assert.ok(unnamedAria.includes("latest Wed Unknown (last measured Queue bucket 2 0 min)"),
    `unnamed series + blank bucket still qualify series and bucket: ${unnamedAria}`);
  await p.evaluate(() => stage.chart({
    chart: "line", title: "Queue", unit: "min",
    labels: ["Mon", "Tue", "Wed"],
    series: [
      { name: "Build", values: [10, 0, null] },
      { name: "Review", values: [12, 2, 47] },
    ],
  }));
  const multiAria = await p.getAttribute("svg.chart", "aria-label") || "";
  assert.ok(!multiAria.includes("latest 0 min"), `multi-series must not announce stale Tuesday as latest: ${multiAria}`);
  assert.ok(multiAria.includes("Build latest Wed Unknown (last measured Build Tue 0 min)"), `Build summary qualified: ${multiAria}`);
  assert.ok(multiAria.includes("Review latest Wed 47 min"), `Review latest included: ${multiAria}`);
  assert.ok(multiAria.includes("peak 47 min") && multiAria.includes("5 measured"), `peak and measured count intact: ${multiAria}`);
  await p.evaluate(() => stage.chart({
    chart: "line", title: "Empty queue", unit: "min",
    labels: ["Mon", "Tue", "Wed"],
    series: [{ name: "Queue", values: [null, null, null] }],
  }));
  const nullAria = await p.getAttribute("svg.chart", "aria-label") || "";
  assert.ok(nullAria.includes("Queue latest Wed Unknown") && !nullAria.includes("last measured") && nullAria.includes("0 measured"),
    `all-null line announces Unknown without last measured: ${nullAria}`);
  await p.setViewportSize({ width: 1280, height: 720 });
  await p.evaluate(() => stage.spec({ kind: "table", title: "Small partial", partial: true, columns: ["WS", "State"], rows: [["a", "ok"], ["b", "ok"]] }));
  assert.match(await p.textContent(".foot"), /Partial data/);
  await p.evaluate(() => stage.spec({ kind: "timeline", title: "Small partial timeline", partial: true, items: [{ at: "10:00", label: "Build" }, { at: "10:05", label: "Test" }] }));
  assert.match(await p.textContent(".foot"), /Partial data/);
  await p.evaluate(() => {
    stage.targets({ "alpha\x1ffeature": 0, "beta\x1ffeature": 1, "local\x1ffeature": 2 });
    stage.spec({ kind: "table", title: "Multi-host", columns: ["Workspace", "Host"], rows: [["feature", "alpha"], ["feature", "beta"], ["feature", "localhost"]] });
  });
  assert.deepEqual(await p.$$eval("table.grid tbody tr", rs => rs.map(r => r.querySelector("a.ws")?.getAttribute("href") ?? null)), ["greenlight-ws:0", "greenlight-ws:1", null]);
  await p.evaluate(() => {
    stage.spec({ kind: "table", title: "Host conflict", columns: ["Workspace", "Host"], hosts: ["beta"], rows: [["feature", "alpha"]] });
  });
  assert.deepEqual(await p.$$eval("table.grid tbody tr", rs => rs.map(r => r.querySelector("a.ws")?.getAttribute("href") ?? null)), [null]);
  await p.evaluate(() => {
    stage.spec({ kind: "table", title: "Ambiguous", columns: ["Workspace", "State"], rows: [["feature", "ok"], ["alpha\x1ffeature", "ok"]] });
  });
  assert.deepEqual(await p.$$eval("table.grid tbody tr", rs => rs.map(r => r.querySelector("a.ws")?.getAttribute("href") ?? null)), [null, null]);
  await p.evaluate(() => {
    stage.targets({ feature: 0 });
    stage.spec({ kind: "table", title: "Explicit host without host targets", columns: ["Workspace", "Host"], rows: [["feature", "beta"]] });
  });
  assert.deepEqual(await p.$$eval("table.grid tbody tr", rs => rs.map(r => r.querySelector("a.ws")?.getAttribute("href") ?? null)), [null]);
  await p.evaluate(() => stage.targets({}));
  await p.evaluate(() => stage.chart({ chart: "pie", title: "Split", labels: ["ok", "missing", "zero"], series: [{ values: [3, null, 0] }] }));
  assert.match(await p.textContent(".legend"), /Unknown missing/);
  await p.evaluate(() => stage.chart({ chart: "line", title: "build-1 memory", unit: "%", min: 0, max: 100, limit: 80, limitLabel: "80% limit",
    labels: ["10:00", "11:00", "12:00", "13:00", "14:00", "15:00"],
    series: [{ name: "mem", values: [60, 72, null, null, 84, 88] }],
    pins: [{ index: 4, label: "Passed 80%", at: "14:00" }] }));
  assert.equal(await p.locator("svg.chart line.gap").count(), 1, "line chart draws dotted baseline across null gap");
  assert.equal(await p.locator("svg.chart line.limit").count(), 1, "line chart draws threshold limit line");
  assert.equal(await p.locator("svg.chart circle.pin-dot").count(), 1, "line chart draws numbered pin");
  assert.equal(await p.locator("svg.chart circle:not(.pin-dot)").count(), 4, "null points do not render circles");
  assert.ok((await p.getAttribute("svg.chart", "aria-label") || "").includes("build-1 memory"));
  const sixty = Array.from({ length: 60 }, (_, i) => i);
  await p.evaluate(n => stage.chart({ chart: "line", title: "60 pts", labels: n.map(i => "t" + i), series: [{ name: "v", values: n }] }), sixty);
  assert.ok((await p.getAttribute("svg.chart", "aria-label") || "").includes("60 measured"), "line chart retains >40 points (#1302)");
  await p.evaluate(() => stage.spec({ kind: "timeline", title: "Merge !42", items: [
    { at: "10:00", label: "CI build", duration_min: 18 },
    { at: "10:18", label: "Review wait", duration_min: 47, tone: "needs" },
    { at: "11:05", label: "Merge", duration_min: 11, tone: "ok" },
  ] }));
  assert.equal(await p.locator(".phases i").count(), 3, "timeline with durations draws proportional phase segments");
  // the native templates: facts in, text only out, in every look
  await p.evaluate(() => stage.spec({ kind: "table", eyebrow: "the board", title: "2 workspaces", columns: ["Workspace", "MR", "CI", "<b>Next</b>"],
    rows: [["auth-login", "#42", "failed", "<img src=x onerror=alert(1)>"], ["billing", "#44", "passed", "merge"]], tones: ["bad", "nope"] }));
  assert.equal(await p.locator("table.grid tbody tr").count(), 2);
  assert.equal(await p.locator("table.grid th").nth(3).textContent(), "<b>Next</b>");
  assert.equal(await p.locator("table.grid img").count(), 0);
  assert.equal(await p.getAttribute("table.grid tbody tr:nth-child(1)", "class"), "bad");
  assert.equal(await p.getAttribute("table.grid tbody tr:nth-child(2)", "class"), null);  // an unknown tone is none
  assert.equal(await p.getAttribute("table.grid tbody tr.bad svg.tone", "aria-label"), "Failed");  // tone is a glyph, not colour alone
  assert.equal(await p.locator("table.grid tbody tr:nth-child(2) svg.tone").count(), 0);
  assert.equal(await p.textContent("table.grid tbody tr.bad td"), "auth-login");
  await p.evaluate(() => stage.spec({ kind: "table", title: "empty", rows: "nope" }));
  assert.equal(await p.locator("table").count(), 0);
  assert.equal(await p.textContent("h1"), "empty");
  await p.evaluate(() => stage.spec({ kind: "timeline", title: "Lately", items: [{ at: "11-20 14:02", label: "parked from voice", detail: "d" }, { at: "11-19", label: "CI failed" }] }));
  assert.equal(await p.locator("ol.timeline li").count(), 2);
  assert.equal(await p.locator("ol.timeline time").first().textContent(), "11-20 14:02");
  await p.evaluate(() => stage.spec({ kind: "diff", title: "2 files changed", files: [{ path: "scripts/dwim.py", add: 300, del: 2 }, { path: "app/stage.html", add: "x", del: 10 }],
    lines: [{ t: "@", s: "@@ -1 +1 @@" }, { t: "+", s: "<script>x</script>" }, { t: "-", s: "old" }] }));
  assert.equal(await p.locator(".diff .f").count(), 2);
  assert.equal(await p.textContent(".diff-sum"), "+300 −12");  // a bad count is 0
  assert.equal(await p.locator("pre.hunk span.a").textContent(), "+<script>x</script>\n");
  assert.equal(await p.locator("pre.hunk script").count(), 0);
  await p.evaluate(() => stage.spec({ kind: "lifecycle", eyebrow: "auth-login", title: "CI failed", at: "3.2", holder: "your agent",
    stages: [{ label: "Define", state: "done" }, { label: "Build", state: "done" }, { label: "Verify", state: "now", detail: "Pipeline green" }, { label: "Review", state: "bogus" }, { label: "Land" }] }));
  assert.equal(await p.locator("ol.life li").count(), 5);
  assert.equal(await p.locator("ol.life li.now").textContent(), "VerifyPipeline green");
  assert.equal(await p.locator("ol.life li.todo").count(), 2);
  assert.match(await p.textContent(".foot"), /at 3\.2 · with your agent/);
  await p.evaluate(() => stage.spec({ kind: "lifecycle", title: "t", stages: [{ label: "Verify", state: "now", tone: "bad" }] }));
  assert.equal(await p.getAttribute("ol.life li.now svg.tone", "aria-label"), "Failed");  // a failure carries the crashed glyph
  await p.evaluate(() => stage.spec({ kind: "timeline", title: "t", items: [{ at: "1", label: "CI failed", tone: "bad" }, { at: "2", label: "x", tone: "nope" }] }));
  assert.equal(await p.locator("ol.timeline svg.tone").count(), 1);
  const KINDS = { table: { columns: ["a"], rows: [["x"]] }, timeline: { items: [{ at: "1", label: "x" }] }, diff: { files: [{ path: "x", add: 1, del: 1 }] },
    lifecycle: { stages: [{ label: "x", state: "now" }] } };
  for (const look of ["default", "phosphor", "orb"]) for (const [kind, o] of Object.entries(KINDS)) {
    await p.evaluate(([l, o]) => { document.documentElement.dataset.look = l; stage.spec(o); }, [look, { kind, title: "t", ...o }]);
    const sel = { table: "table.grid td", timeline: "ol.timeline b", diff: ".diff .p", lifecycle: "ol.life b" }[kind];
    assert.ok(await p.isVisible(sel), `${look} ${kind}`);
    assert.equal(await p.locator(sel).first().textContent(), "x", `${look} ${kind}`);
  }
  await p.evaluate(() => { delete document.documentElement.dataset.look; });
  await p.evaluate(() => stage.wait("One minute", "Scanning"));
  assert.match(await p.textContent("#s"), /One minute\s*Scanning/);
  for (const look of ["default", "phosphor", "orb"]) {  // every look keeps the text visible
    await p.evaluate(l => { document.documentElement.dataset.look = l; stage.spec({ title: "t", kind: "stat", stat: "3", items: [{ label: "ci", detail: "passed" }] }); }, look);
    assert.ok(await p.isVisible(".items.stat span"), look);
  }
  // the [screen] text: the spoken gist as a lead, the detail's markdown read as structure and drawn as text only
  await p.evaluate(() => { delete document.documentElement.dataset.look; stage.text({ lead: "Two reviews need you.",
    md: "## Waiting\n- **!4834** fixes `ws_state.py`\n- [!5013](https://x/5013) adds tests\n  and docs\n\n1. merge\n2. deploy\n\nLatest commit abc1234.\n<img src=x onerror=alert(1)>\n```\n<script>x</script>\n```" }); });
  assert.equal(await p.textContent("#s.doc .lead"), "Two reviews need you.");
  assert.equal(await p.textContent(".doc h2"), "Waiting");
  assert.deepEqual(await p.locator(".doc ul li").allTextContents(), ["!4834 fixes ws_state.py", "!5013 adds tests and docs"]);
  assert.equal(await p.textContent(".doc ul li b"), "!4834");
  assert.equal(await p.textContent(".doc ul li code"), "ws_state.py");
  assert.deepEqual(await p.locator(".doc ol li").allTextContents(), ["merge", "deploy"]);
  assert.equal(await p.locator(".doc img, .doc script").count(), 0);  // markup never runs
  assert.deepEqual(await p.$$eval(".doc a", as => as.map(a => [a.getAttribute("href"), a.textContent, a.attributes.length])),
    [["https://x/5013", "!5013", 1]]);  // the one web link is a link (issue 208 phase 5): its href and nothing else
  assert.equal(await p.textContent(".doc pre"), "<script>x</script>");
  assert.match(await p.textContent(".doc"), /Latest commit abc1234\.<img src=x onerror=alert\(1\)>/);  // the screen keeps the hash (and the line break)
  // a pipe table becomes the grid, its cells text; numbered steps split by code keep counting
  await p.evaluate(() => stage.text({ md: "| MR | CI |\n|---|:--:|\n| **!1** | <b>ok</b> |\n| !2 | failed |\n\n1. build\n```\nmake\n```\n2. deploy" }));
  assert.deepEqual(await p.locator(".doc table.grid th").allTextContents(), ["MR", "CI"]);
  assert.deepEqual(await p.locator(".doc table.grid tbody td").allTextContents(), ["!1", "<b>ok</b>", "!2", "failed"]);
  assert.equal(await p.locator(".doc table.grid td b").textContent(), "!1");
  assert.deepEqual(await p.$$eval(".doc ol", ls => ls.map(l => l.start)), [1, 2]);
  await p.evaluate(() => stage.text({ md: "1. **[!5355](https://x/5355): decode fix.** Review it, `now`." }));  // Chief bolds its links
  assert.equal(await p.textContent(".doc ol li"), "!5355: decode fix. Review it, now.");
  assert.equal(await p.textContent(".doc ol li b"), "!5355: decode fix.");
  // lines keep their breaks; emphasis, a quote and a rule are drawn, not shown as marks; snake_case stays as written
  await p.evaluate(() => stage.text({ md: "CI: green\nReview: *waiting* on _Sam_\n\n> held by its goal\n> until Friday\n\n---\nsee my_var_name" }));
  assert.equal(await p.locator(".doc p").first().locator("br").count(), 1);
  assert.deepEqual(await p.locator(".doc em").allTextContents(), ["waiting", "Sam"]);
  assert.equal(await p.textContent(".doc p.quote"), "held by its goaluntil Friday");
  assert.equal(await p.locator(".doc hr").count(), 1);
  assert.equal(await p.textContent(".doc p:last-child"), "see my_var_name");
  await p.evaluate(() => stage.text({ md: "**!12 — *blocked* on review**\n\nTouches *.py and *.js files" }));  // em in bold; globs aren't em
  assert.equal(await p.textContent(".doc p b"), "!12 — blocked on review");
  assert.equal(await p.textContent(".doc p b em"), "blocked");
  assert.equal(await p.textContent(".doc p:last-child"), "Touches *.py and *.js files");
  assert.equal(await p.locator(".doc p:last-child em").count(), 0);
  // bold+em, trailing/leading em in bold, inline code inside emphasis, snake_case in _em_, formatted links
  await p.evaluate(() => stage.text({ md: "**!12 — *blocked*** and ***urgent*** and ***first* rest**\n\n**Use `**kwargs` here** · *Touches `*.py` files* · _fix ws_state.py_\n\n[**!5013**](https://x/5013) in [`ws_state.py`](https://x/ws)" }));
  assert.deepEqual(await p.locator(".doc p").nth(0).locator("b").allTextContents(), ["!12 — blocked", "urgent", "first rest"]);
  assert.deepEqual(await p.locator(".doc p").nth(0).locator("b em").allTextContents(), ["blocked", "urgent", "first"]);
  assert.equal(await p.locator(".doc p").nth(1).locator("b code").textContent(), "**kwargs");
  assert.equal(await p.locator(".doc p").nth(1).locator("em code").textContent(), "*.py");
  assert.deepEqual(await p.locator(".doc p").nth(1).locator("em").allTextContents(), ["Touches *.py files", "fix ws_state.py"]);
  assert.equal(await p.locator(".doc p").nth(2).locator("b").textContent(), "!5013");
  assert.equal(await p.locator(".doc p").nth(2).locator("code").textContent(), "ws_state.py");
  // unmatched * / ` runs stay literal (never recurse/stack-overflow), unclosed brackets stay linear, inline triple backticks aren't fences
  const t0 = Date.now();
  await p.evaluate(() => stage.text({ md: "- *****\n- " + "*".repeat(10000) + "\n\nUse ``` for fences\n\n```stage``` blocks draw charts.\n\n" + "[a](".repeat(16000) }));
  assert.ok(Date.now() - t0 < 2000, "inline stayed linear on unclosed brackets and long star runs");
  assert.equal(await p.locator(".doc ul li").nth(0).textContent(), "*****");
  assert.equal(await p.locator(".doc ul li b").count(), 0);
  assert.equal(await p.locator(".doc pre").count(), 0);
  assert.equal(await p.locator(".doc p").nth(0).locator("code").count(), 0);
  assert.equal(await p.locator(".doc p").nth(1).textContent(), "stage blocks draw charts.");
  assert.equal(await p.locator(".doc p").nth(1).locator("code").textContent(), "stage");
  // pipe tables keep pipes inside inline code and escaped pipes, and keep `-` data rows after the header divider
  await p.evaluate(() => stage.text({ md: "| Command | Ok |\n|---|---|\n| `a | b` | a \\| b |\n| - | - |" }));
  assert.deepEqual(await p.locator(".doc table.grid tbody td").allTextContents(), ["a | b", "a | b", "-", "-"]);
  assert.equal(await p.locator(".doc table.grid tbody td code").textContent(), "a | b");
  await p.evaluate(() => stage.text({ md: "just text" }));
  assert.equal(await p.locator(".doc .lead").count(), 0);
  assert.equal(await p.textContent(".doc p"), "just text");
  await p.evaluate(() => stage.text(null));
  assert.equal(await p.locator("#s.doc").count(), 1);
  for (const look of ["default", "phosphor"]) {
    await p.evaluate(l => { document.documentElement.dataset.look = l; stage.text({ lead: "Gist.", md: "- one" }); }, look);
    assert.ok(await p.isVisible(".doc li"), look);
  }
  await p.evaluate(() => { delete document.documentElement.dataset.look; });
  // the status line (issue 176): hidden until there's one, text only, updated in place, kept across cards, cleared by ""
  assert.equal(await p.isVisible("#status"), false);
  await p.evaluate(() => stage.status("Checking <b>PR 153</b>'s CI."));
  assert.equal(await p.textContent("#status span"), "Checking <b>PR 153</b>'s CI.");
  assert.equal(await p.locator("#status b").count(), 0);
  assert.equal(await p.getAttribute("#status svg.tone", "aria-label"), "Now");  // the working glyph, not colour alone
  assert.ok(await p.evaluate(() => document.body.classList.contains("status")));  // the card makes room above it
  await p.evaluate(() => { document.querySelector("#status span").dataset.mark = "same"; stage.status("Still waiting on the test run."); });
  assert.equal(await p.getAttribute("#status span", "data-mark"), "same");  // in place, no re-entry
  assert.equal(await p.textContent("#status span"), "Still waiting on the test run.");
  await p.evaluate(() => stage.spec({ title: "new card", kind: "list", items: [] }));
  assert.ok(await p.isVisible("#status"));  // a new card doesn't take it down
  assert.equal(await p.$eval("#status", e => getComputedStyle(e).position), "fixed");
  await p.evaluate(() => stage.status(""));
  assert.equal(await p.isVisible("#status"), false);
  assert.ok(await p.evaluate(() => !document.body.classList.contains("status")));
  await p.evaluate(() => stage.status(null));
  assert.equal(await p.isVisible("#status"), false);
  await p.evaluate(() => { stage.status("Reading the logs."); document.documentElement.dataset.look = "phosphor"; });
  assert.equal(await p.isVisible("#status svg.tone"), false);  // Phosphor: a $ prompt instead of the glyph
  assert.equal(await p.$eval("#status span", e => getComputedStyle(e, "::before").content), '"$ "');
  await p.evaluate(() => { stage.html("<p>page</p>"); });  // Chief's own page ends above the strip, in every look
  assert.ok(await p.evaluate(() => (s => s.offsetTop + s.offsetHeight)(document.getElementById("s")) <= document.getElementById("status").offsetTop + 0.5));
  await p.evaluate(() => { delete document.documentElement.dataset.look; });
  assert.ok(await p.evaluate(() => (s => s.offsetTop + s.offsetHeight)(document.getElementById("s")) <= document.getElementById("status").offsetTop + 0.5));
  await p.evaluate(() => stage.status(""));
  assert.ok(await p.evaluate(() => document.getElementById("s").getBoundingClientRect().bottom >= innerHeight - 0.5));  // and fills it again without one
  // narrow stage wraps long inline code paths/hashes without horizontal overflow, and replacing a scrolled doc resets scroll to top
  await p.setViewportSize({ width: 340, height: 320 });
  await p.evaluate(() => stage.text({ lead: "Long items.",
    md: Array.from({ length: 24 }, (_, i) => `- \`scripts/deeply/nested/module_${i}.py\` at \`0123456789abcdef0123456789abcdef01234567\``).join("\n") }));
  assert.ok(await p.evaluate(() => document.body.scrollWidth <= window.innerWidth + 1 && document.documentElement.scrollWidth <= window.innerWidth + 1), "narrow .doc wraps long inline code");
  await p.evaluate(() => { document.body.scrollTop = 300; window.scrollTo(0, 300); });
  assert.ok(await p.evaluate(() => Math.max(window.scrollY, document.body.scrollTop, document.documentElement.scrollTop) > 0), "scrolled before replacement");
  await p.evaluate(() => stage.text({ lead: "Next long reply.", md: Array.from({ length: 24 }, (_, i) => `- next item ${i}`).join("\n") }));
  assert.equal(await p.evaluate(() => Math.max(window.scrollY, document.body.scrollTop, document.documentElement.scrollTop)), 0, "new stage render resets scroll to top");
  // streaming (issue 208): the [screen] text drawn as it's written. Settled blocks keep their nodes, the last is patched in
  // place, new ones are appended and rise in; the scroll stays; a caret on the block being written; half-written markdown waits.
  await p.setViewportSize({ width: 640, height: 720 });
  await p.evaluate(() => stage.text({ lead: "Two reviews need you.", md: "First para", live: true }));
  assert.equal(await p.locator("#s.doc.streaming").count(), 1);
  assert.equal(await p.locator(".doc .caret").count(), 1);
  assert.equal(await p.$eval(".doc .caret", c => c.parentElement.tagName), "P");
  await p.evaluate(() => { document.querySelector(".doc .lead").dataset.mark = "lead"; document.querySelector(".doc p:not(.lead)").dataset.mark = "p1"; });
  await p.evaluate(() => stage.text({ lead: "Two reviews need you.", md: "First paragraph.\n\n- one\n- tw", live: true }));
  assert.equal(await p.getAttribute(".doc .lead", "data-mark"), "lead");
  assert.equal(await p.getAttribute(".doc p:not(.lead)", "data-mark"), "p1");  // patched in place, not redrawn
  assert.equal(await p.textContent(".doc p:not(.lead)"), "First paragraph.");
  assert.equal(await p.locator(".doc p.fresh:not(.lead)").count(), 0);  // the patched block doesn't rise again
  assert.equal(await p.locator(".doc ul.fresh").count(), 1);  // the new list rises in
  assert.equal(await p.$eval(".doc .caret", c => c.parentElement.textContent), "tw");  // on the item being written
  await p.evaluate(() => { document.querySelector(".doc li").dataset.mark = "li1"; });
  await p.evaluate(() => stage.text({ lead: "Two reviews need you.", md: "First paragraph.\n\n- one\n- two\n- three **bo", live: true }));
  assert.equal(await p.getAttribute(".doc li", "data-mark"), "li1");  // earlier items keep their nodes
  assert.deepEqual(await p.locator(".doc li").allTextContents(), ["one", "two", "three"]);  // the unclosed ** waits
  assert.equal(await p.locator(".doc li.fresh").count(), 1);
  for (const [md, want] of [["see `scr", "see"], ["open [!12](https://x/1", "open"], ["open [!12", "open"], ["a [!12](u) b", "a !12 b"],
                            ["**done** and `x`", "done and x"], ["```\nmake **", "make **"],
                            // the reviewers' repros: a marker at an item's or heading's start, ** in code, single emphasis, bare markers
                            ["Intro.\n\n- one\n- **two", "Intro.one"], ["1. **merge", ""], ["## **Bold", ""], ["hello\n-", "hello"],
                            ["Para\n``", "Para"], ["use `**` for bold", "use ** for bold"], ["`arr[`", "arr["], ["a *em", "a"],
                            ["a *em* b", "a em b"], ["x ***both**", "x"], ["see _Sam", "see"], ["a b _", "a b"], ["see ``foo", "see"], ["see ``ab`` ok", "see ab ok"], ["Totals: 3 * 4 = 12 and *don", "Totals: 3 * 4 = 12 and"], ["x\n\n1", "x"], ["my_var_name", "my_var_name"],
                            ["- [ ] task", "[ ] task"], ["```\nmake\n``", "make"], ["* a bullet", "a bullet"], ["```x``` inline", "x inline"]]) {
    await p.evaluate(m => stage.text({ md: "", live: false }) || stage.text({ md: m, live: true }), md);
    assert.equal((await p.textContent("#s")).trim(), want, md);
  }
  // a long stream keeps its scroll: no jump back to the top while it grows
  await p.evaluate(() => stage.text({ lead: "Long.", md: Array.from({ length: 40 }, (_, i) => `- item ${i}`).join("\n"), live: true }));
  // the card has landed before you scroll: on a loaded runner its entrance (#s's `in`, the list's `rise`: translateY 4px → 0)
  // can still be running at the next patch, and WebKit's scroll anchoring follows it 1–2px up. Finish them on the page's
  // animation clock, not real time
  await p.evaluate(() => document.getElementById("s").getAnimations({ subtree: true }).forEach(a => a.finish()));
  await p.evaluate(() => { document.body.scrollTop = 200; window.scrollTo(0, 200); });
  const before = await p.evaluate(() => Math.max(window.scrollY, document.body.scrollTop));
  await p.evaluate(() => stage.text({ lead: "Long.", md: Array.from({ length: 44 }, (_, i) => `- item ${i}`).join("\n"), live: true }));
  assert.ok(before > 0 && await p.evaluate(() => Math.max(window.scrollY, document.body.scrollTop)) === before, "streaming keeps the scroll");
  // the end: same page as a one-shot draw of the whole text, the caret gone, the stream closed
  const md = "Intro.\n\n## Next\n\n1. **merge** !12\n2. rebase `main`\n\n| a | b |\n|---|---|\n| 1 | 2 |";
  await p.evaluate(m => { stage.wait("One minute", ""); for (let i = 1; i <= m.length; i += 7) stage.text({ lead: "Gist.", md: m.slice(0, i), live: true });
                          stage.text({ lead: "Gist.", md: m }); }, md);
  const streamed = await p.$eval("#s", e => [e.className, e.innerHTML.replace(/ class="fresh"| fresh/g, "")]);
  await p.evaluate(m => { stage.wait("One minute", ""); stage.text({ lead: "Gist.", md: m }); }, md);
  const oneShot = await p.$eval("#s", e => [e.className, e.innerHTML]);
  assert.deepEqual(streamed, oneShot, "a finished stream leaves the card a one-shot draw does");
  // a table whose header row gains an empty cell: same text, another column, which the finished card has too
  const tmd = "| one |\n|---|\n| 1 |";
  await p.evaluate(m => { stage.wait("x", ""); stage.text({ md: "| one |", live: true }); stage.text({ md: "| one ||", live: true }); stage.text({ md: m.replace("| one |", "| one ||") }); }, tmd);
  const tStreamed = await p.$eval("#s", e => e.innerHTML.replace(/ class="fresh"| fresh/g, ""));
  await p.evaluate(m => { stage.wait("x", ""); stage.text({ md: m.replace("| one |", "| one ||") }); }, tmd);
  assert.equal(tStreamed, await p.$eval("#s", e => e.innerHTML), "a table that gains a column ends as a one-shot draw");
  assert.equal(await p.locator(".caret").count(), 0);
  // caret stays out of void <hr> and empty <tbody> while streaming; list items patch markup changes; 4-tick fences stay open over 3-tick lines
  await p.evaluate(() => { stage.wait("x", ""); stage.text({ md: "Intro.\n\n---", live: true }); });
  assert.equal(await p.$eval(".doc .caret", c => c.parentElement.id), "s");
  await p.evaluate(() => stage.text({ md: "Intro.\n\n---\n\nAfter.", live: true }));
  assert.equal(await p.$eval(".doc .caret", c => c.parentElement.tagName), "P");
  await p.evaluate(() => { stage.wait("x", ""); stage.text({ md: "| PR | CI |", live: true }); });
  assert.equal(await p.$eval(".doc .caret", c => c.parentElement.tagName), "TH");
  await p.evaluate(() => stage.text({ md: "| PR | CI |\n|---|---|\n| !1 | ok |", live: true }));
  assert.equal(await p.$eval(".doc .caret", c => c.parentElement.tagName), "TD");
  await p.evaluate(() => { stage.wait("x", ""); stage.text({ md: "- alpha", live: true }); stage.text({ md: "- **alpha**" }); });
  assert.equal(await p.$eval(".doc ul li", e => e.innerHTML), "<b>alpha</b>");
  await p.evaluate(() => { stage.wait("x", ""); stage.text({ md: "2. second", live: true }); stage.text({ md: "1. first" }); });
  assert.equal(await p.$eval(".doc ol", e => e.start), 1);
  await p.evaluate(() => { stage.wait("x", ""); stage.text({ md: "````md\n```\n**raw", live: true }); });
  assert.equal(await p.textContent(".doc pre"), "```\n**raw");
  await p.evaluate(() => { stage.wait("x", ""); stage.text({ md: "````md\ncode\n```", live: true }); });
  assert.equal(await p.textContent(".doc pre"), "code");
  // cards are top-aligned, and new lines rise in once (opacity and transform), with no motion under reduced motion
  await p.evaluate(() => stage.spec({ title: "short", kind: "list", items: [] }));  // a short card sits at the top, not centred
  assert.ok(await p.$eval("#s h1", e => e.getBoundingClientRect().top) < 40, "top-aligned");
  await p.evaluate(() => { stage.wait("x", ""); stage.text({ md: "a", live: true }); stage.text({ md: "a\n\nb", live: true }); });
  assert.equal(await p.$eval(".doc p.fresh", e => getComputedStyle(e).animationName), "rise");
  assert.equal(await p.$eval(".doc p.fresh", e => getComputedStyle(e).animationIterationCount), "1");
  await p.emulateMedia({ reducedMotion: "reduce" });
  assert.equal(await p.$eval(".doc p.fresh", e => getComputedStyle(e).animationName), "none");
  await p.emulateMedia({ reducedMotion: "no-preference" });
  // markup in a streamed reply is text, as in a one-shot draw
  await p.evaluate(() => stage.text({ md: "<img src=x onerror=alert(1)> and **<b>x</b>**", live: true }));
  assert.equal(await p.locator(".doc img, .doc p > b > b").count(), 0);
  // thinking (refactored bidirectional transitions): holding dissolves the displayed card cleanly into #s.thinking and
  // scatters needles into the Kuramoto field (keeping the card in history); with motion off or reduced motion, a still skeleton stands in.
  await p.evaluate(() => { stage.status(""); stage.text({ lead: "Last answer.", md: "- one\n- two" }); stage.hold("Looking up !12"); });
  assert.equal(await p.locator("#s.thinking").count(), 1);
  assert.equal(await p.locator("#s.held").count(), 0);
  assert.ok(["scatter", "think"].includes(await p.evaluate(() => document.body.dataset.fx)));
  assert.equal(await p.textContent("#status span"), "Looking up !12");
  assert.equal(await p.getAttribute("#status svg.tone", "aria-label"), "Now");  // the glyph with the colour
  const nowCol = await p.evaluate(() => { const t = document.createElement("i"); t.style.color = "var(--now)"; document.body.append(t); const c = getComputedStyle(t).color; t.remove(); return c; });
  assert.equal(await p.$eval("#status span", e => getComputedStyle(e).color), nowCol);
  // the dissolved card is still preserved in card history and can be stepped back to, then forward back to thinking
  await p.evaluate(() => stage.back());
  assert.equal(await p.textContent("#s .lead"), "Last answer.");
  await p.evaluate(() => stage.forward());
  assert.equal(await p.locator("#s.thinking").count(), 1);
  assert.equal(await p.evaluate(() => document.body.dataset.fx), "think");
  // a second hold while already thinking keeps the thinking canvas and updates the status line in place
  await p.evaluate(() => stage.hold("Still looking"));
  assert.equal(await p.locator("#s.thinking").count(), 1);
  assert.equal(await p.textContent("#status span"), "Still looking");
  await p.evaluate(() => stage.spec({ kind: "table", title: "Board", columns: ["MR"], rows: [["!12"]] }));  // the instant card wins
  assert.equal(await p.locator("#s.thinking").count(), 0);
  assert.ok(await p.isVisible("#status"));  // the strip stays until Chief speaks
  // with Thinking motion off (or Reduced Motion), stage.hold falls back to the still skeleton so the stage is never blank
  await p.evaluate(() => { document.documentElement.dataset.motion = "off"; stage.wait("Listening", "Say something."); stage.hold("Thinking"); });
  assert.equal(await p.locator("#s.skeleton .skel i").count(), 5);
  assert.equal(await p.locator("#s.skeleton .skel i.lead").count(), 1);
  assert.equal(await p.$eval(".skel i.lead", e => Math.round(e.getBoundingClientRect().height * 100) / 100), 12);
  assert.equal(await p.$eval(".skel i:not(.lead)", e => [Math.round(e.getBoundingClientRect().height * 100) / 100, getComputedStyle(e).borderTopLeftRadius].join()), "8,4px");
  assert.equal(await p.$eval(".skel i", e => getComputedStyle(e).animationName), "none");  // no shimmer
  assert.equal(await p.locator("#s.skeleton h1, #s.skeleton .cursor").count(), 0);  // no wait card
  await p.evaluate(() => stage.hold(null));
  assert.equal(await p.locator("#s.skeleton").count(), 1);
  for (const scheme of ["light", "dark"]) {  // the skeleton's bars show on the stage in both themes
    await p.emulateMedia({ colorScheme: scheme }); await p.evaluate(() => { stage.wait("Listening", ""); stage.hold("x"); });
    assert.notEqual(await p.$eval(".skel i", e => getComputedStyle(e).backgroundColor), await p.$eval("body", e => getComputedStyle(e).backgroundColor), scheme);
  }
  await p.emulateMedia({ colorScheme: "light" });
  await p.evaluate(() => { document.documentElement.dataset.motion = "on"; stage.status(""); });
  await p.evaluate(() => stage.text({ lead: "Gist.", md: "- a", live: true }));  // the stream replaces the skeleton
  assert.equal(await p.locator("#s.skeleton, .skel").count(), 0);
  // holding mid-stream ends the old stream so the next turn's stream draws a fresh card with a visible caret
  await p.evaluate(() => stage.hold("Next turn"));
  assert.equal(await p.locator("#s.thinking").count(), 1);
  assert.equal(await p.locator(".caret").count(), 0);
  await p.evaluate(() => stage.text({ lead: "Next.", md: "- b", live: true }));
  assert.equal(await p.locator("#s.doc.streaming").count(), 1);
  assert.equal(await p.locator(".caret").count(), 1);
  assert.notEqual(await p.$eval(".caret", c => getComputedStyle(c).display), "none");
  await p.evaluate(() => stage.status(""));
  // The thinking & reactive field (DESIGN.md §10.18): scatter from display, Kuramoto drift while Chief works, rolling frontier
  // for streaming text, local zero-jump reveal for cards, subtle reactive ambient in open whitespace (quiet on full cards).
  await p.setViewportSize({ width: 800, height: 500 });
  const fxNow = () => p.evaluate(() => document.body.dataset.fx), born = () => p.$eval("#s", e => e.classList.contains("born"));
  const settled = () => p.waitForFunction(() => !document.body.dataset.fx && !document.getElementById("s").classList.contains("born"));
  const ink = title => p.evaluate(title => {  // how many pixels the field has inked: over the stage, or over the wait card's title
    const c = document.getElementById("fx"), d = c.width / innerWidth; let box = { left: 0, top: 0, width: innerWidth, height: innerHeight };
    if (title) { const r = document.createRange(); r.selectNodeContents(document.querySelector("h1").firstChild); box = r.getBoundingClientRect(); }
    const px = c.getContext("2d").getImageData(Math.round(box.left * d), Math.round(box.top * d), Math.max(1, Math.round(box.width * d)), Math.max(1, Math.round(box.height * d))).data;
    let n = 0; for (let i = 3; i < px.length; i += 4) if (px[i] > 8) n++; return n; }, title);
  // Display -> Thinking scatter -> settles into think -> Streaming Rolling Frontier -> settles on live:false
  const afterHold = await p.evaluate(() => { stage.voice("off", 0); stage.text({ lead: "Previous answer.", md: "- line one\n- line two" }); stage.hold("Working"); return document.body.dataset.fx; });
  assert.equal(afterHold, "scatter", "holding a displayed card starts the scatter transition");
  await p.waitForFunction(() => document.body.dataset.fx === "think");
  assert.ok(await ink() > 2000, "full thinking field draws needles across the stage");
  await p.evaluate(() => stage.text({ lead: "Answer", md: "First line", live: true }));
  assert.equal(await born(), false, "the first streamed text is not delayed behind .born");
  assert.equal(await fxNow(), "frontier", "streaming text engages the rolling frontier instead of hard-stopping");
  assert.equal(await p.textContent("#s p:not(.lead)"), "First line");
  await p.waitForTimeout(180);
  assert.ok(await ink() > 500, "rolling frontier keeps needles active below the growing text");
  await p.evaluate(() => stage.text({ lead: "Answer", md: "First line\n\nSecond paragraph\n\n- bullet one\n- bullet two", live: true }));
  assert.equal(await fxNow(), "frontier");
  await p.evaluate(() => stage.text({ lead: "Answer", md: "First line\n\nSecond paragraph\n\n- bullet one\n- bullet two" }));
  await settled();
  assert.equal(await ink(), 0, "rolling frontier settles cleanly once the stream finishes");
  await p.evaluate(() => stage.wait("Listening", "")); await settled();
  assert.equal(await ink(), 0);  // voice off: nothing moves on Listening
  await p.evaluate(() => stage.wait("One minute", "Reading the diff"));
  assert.equal(await fxNow(), "think");
  await p.waitForTimeout(450);
  assert.ok(await ink() > 2000, "needles are drawn while Chief works");
  assert.equal(await ink(true), 0, "and keep clear of the wait card's words");
  assert.equal(await p.$eval("#fx", e => getComputedStyle(e).pointerEvents + e.getAttribute("aria-hidden")), "nonetrue");  // decoration: not in the way, not read out
  await p.evaluate(() => stage.wait("One minute", "Still reading"));  // a new status line: the field carries on
  assert.equal(await fxNow(), "think");
  await p.evaluate(() => stage.spec({ title: "Three workspaces need you", kind: "list", items: [{ label: "one", detail: "review is in" }, { label: "two", detail: "ready to merge" }] }));
  assert.equal(await fxNow(), "reveal");
  assert.equal(await p.$eval("#s", e => getComputedStyle(e).opacity), "0", "the card waits briefly for the needles to converge");
  await p.evaluate(() => stage.spec({ title: "Four workspaces need you", kind: "list", items: [{ label: "one" }] }));  // a newer card mid-reveal takes over
  assert.ok(await born());
  await p.waitForFunction(() => !document.getElementById("s").classList.contains("born"));
  assert.equal(await p.$eval("#s", e => getComputedStyle(e).animationName), "fade", "materializes cleanly in place with zero vertical jump");
  assert.match(await p.textContent("h1"), /Four/);
  await settled();
  assert.equal(await ink(), 0, "and the field is gone");
  await p.evaluate(() => stage.spec({ title: "No thinking first", items: [{ label: "a" }] }));  // a card with no wait before it just enters
  assert.ok(!(await born()) && (await fxNow()) === undefined);
  await p.evaluate(() => { stage.wait("One minute", "x"); stage.spec({ title: "Fast answer", items: [{ label: "a" }] }); });  // nor one before the needles show
  assert.ok(!(await born()));
  await settled();
  await p.evaluate(() => { document.documentElement.dataset.motion = "off"; stage.wait("One minute", "x"); });  // Settings ▸ Thinking motion, off
  assert.equal(await fxNow(), undefined);
  await p.evaluate(() => stage.spec({ title: "t", items: [{ label: "a" }] }));
  assert.ok(!(await born()));
  await p.evaluate(() => { document.documentElement.dataset.motion = "on"; stage.wait("One minute", "x"); });
  assert.equal(await fxNow(), "think");
  await p.evaluate(() => { document.documentElement.dataset.motion = "off"; });  // switched off mid-thought: it stops by itself
  await settled();
  // Off mid-thought, then back on during the fade: still one animation loop, not two (each frame's callbacks share its timestamp)
  await p.evaluate(() => { const raf = window.requestAnimationFrame; window.fxTicks = [];
    window.requestAnimationFrame = cb => raf(t => { window.fxTicks.push(t); cb(t); });
    document.documentElement.dataset.motion = "on"; stage.wait("One minute", "x"); });
  await p.waitForTimeout(300);
  await p.evaluate(() => { document.documentElement.dataset.motion = "off"; });
  await p.waitForTimeout(60);
  await p.evaluate(() => { document.documentElement.dataset.motion = "on"; stage.wait("One minute", "y"); window.fxTicks = []; });
  await p.waitForTimeout(300);
  assert.ok(await p.evaluate(() => { const t = window.fxTicks; return t.length > 3 && new Set(t).size === t.length; }), "one frame loop after a switch-off mid-thought");
  await p.evaluate(() => { stage.wait("Listening", ""); }); await settled();
  await p.emulateMedia({ reducedMotion: "reduce" });
  await p.evaluate(() => stage.wait("One minute", "x"));
  assert.equal(await fxNow(), undefined);  // Reduce Motion: no loop, and the card fades in as before
  assert.equal(await p.$eval("#fx", e => getComputedStyle(e).display), "none");
  await p.evaluate(() => stage.spec({ title: "t", items: [{ label: "a" }] }));
  assert.ok(!(await born()));
  await p.emulateMedia({ reducedMotion: "no-preference" });
  await p.evaluate(() => stage.wait("One minute", "x"));
  await p.setViewportSize({ width: 640, height: 400 });  // the window changes size mid-thought: the field is laid out phase-safely
  await p.waitForTimeout(300);
  assert.ok((await fxNow()) === "think" && (await ink()) > 1000 && await p.evaluate(() => Math.abs(document.getElementById("fx").width / innerWidth - Math.min(2, devicePixelRatio)) < .01));
  await p.evaluate(() => stage.html("<p>page</p>"));  // Chief's own page gets guide lines: needles converge cleanly and emerge
  assert.ok((await fxNow()) === "reveal" && await born());
  await p.setViewportSize({ width: 800, height: 500 });  // a resize mid-reveal retargets smoothly and still settles
  await settled();
  assert.equal(await born(), false);
  await p.evaluate(() => { stage.wait("One minute", "x"); stage.wait("Listening", "Go on"); });  // your turn ends the thinking
  await settled();
  // Subtle reactive ambient state: alive in open whitespace below short cards while listening/speaking, completely quiet when
  // a card fills the viewport, when muted, or on typed-chat canvas
  await p.setViewportSize({ width: 800, height: 500 });
  await p.evaluate(() => { stage.spec({ title: "Short card", kind: "list", items: [{ label: "one" }] }); stage.voice("listen", 0.55); });
  await p.waitForTimeout(380);
  assert.equal(await fxNow(), "listen", "subtle reactive listen state runs in open whitespace below a short card");
  assert.ok(await ink() > 200, "ambient needles draw in the open floor below the short card");
  const inkOverCard = () => p.evaluate(() => {
    const c = document.getElementById("fx"), g = c.getContext("2d"), d = c.width / innerWidth;
    const bot = Math.max(...[...document.getElementById("s").children].map(e => e.getBoundingClientRect().bottom));
    const px = g.getImageData(0, 0, Math.round(innerWidth * d), Math.max(1, Math.round(bot * d))).data;
    let n = 0; for (let i = 3; i < px.length; i += 4) if (px[i] > 8) n++; return n;
  });
  assert.equal(await inkOverCard(), 0, "ambient needles never draw over displayed card text");
  await p.evaluate(() => stage.voice("speak", 0.65));
  await p.waitForTimeout(160);
  assert.equal(await fxNow(), "speak");
  assert.equal(await inkOverCard(), 0, "speaking ambient needles stay strictly below card content");
  // Options appended after a card update the ambient floor so needles clear the option buttons too
  await p.evaluate(() => stage.options(["Merge it", "Hold"]));
  await p.waitForTimeout(120);
  assert.equal(await inkOverCard(), 0, "ambient needles clear option buttons added after settle");
  // Full-height card: stays completely quiet (no ambient loop, zero ink)
  await p.evaluate(() => stage.text({ lead: "Tall reply.", md: Array.from({ length: 28 }, (_, i) => `- item ${i} fills the viewport`).join("\n") }));
  await settled();
  assert.equal(await ink(), 0, "full-height card keeps the stage completely quiet");
  // Muted: settles to completely quiet even on a short card
  await p.evaluate(() => { stage.spec({ title: "Short card", kind: "list", items: [{ label: "one" }] }); stage.voice("listen", 0.5); });
  await p.waitForTimeout(260);
  assert.equal(await fxNow(), "listen");
  await p.evaluate(() => stage.voice("muted", 0));
  await settled();
  assert.equal(await ink(), 0, "muted mic keeps the ambient field completely quiet");
  await p.evaluate(() => stage.voice("off", 0));
  const inkWords = () => p.evaluate(() => {  // inked pixels over every line of the wait card's words
    const c = document.getElementById("fx"), g = c.getContext("2d"), d = c.width / innerWidth, r = document.createRange(), tw = document.createTreeWalker(document.getElementById("s"), NodeFilter.SHOW_TEXT);
    let n = 0; for (let t = tw.nextNode(); t; t = tw.nextNode()) { if (!t.nodeValue.trim()) continue; r.selectNodeContents(t);
      for (const b of r.getClientRects()) { const px = g.getImageData(Math.round(b.left * d), Math.round(b.top * d), Math.max(1, Math.round(b.width * d)), Math.max(1, Math.round(b.height * d))).data;
        for (let i = 3; i < px.length; i += 4) if (px[i] > 8) n++; } }
    return n; });
  for (const height of [360, 450, 522, 603, 693]) {  // the status strip lifts the wait card's words: the needles make way again
    await p.setViewportSize({ width: 800, height });
    await p.evaluate(() => stage.wait("One minute", "Reading the diff")); await p.waitForTimeout(400);
    await p.evaluate(() => stage.status("Running the tests"));
    let over = 0; for (let k = 0; k < 8; k++) { await p.waitForTimeout(100); over = Math.max(over, await inkWords()); }
    assert.equal(over, 0, `needles keep clear of the words lifted by the status strip (${height}px)`);
    await p.evaluate(() => { stage.status(""); stage.wait("Listening", ""); }); await settled();
  }
  const needle = () => p.evaluate(() => { const c = document.getElementById("fx"), px = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
    for (let i = 3; i < px.length; i += 4) if (px[i] > 8) return px[i - 3] + px[i - 2] + px[i - 1]; return -1; });  // one inked pixel's r+g+b
  await p.emulateMedia({ colorScheme: "light" });
  await p.evaluate(() => stage.wait("One minute", "x")); await p.waitForTimeout(400);
  const lightInk = await needle();
  await p.emulateMedia({ colorScheme: "dark" }); await p.waitForTimeout(150);  // the window turns dark mid-thought: the needles follow
  const darkInk = await needle();
  assert.ok(lightInk >= 0 && lightInk < 300 && darkInk > 400, `needle ink follows the appearance (${lightInk} → ${darkInk})`);
  await p.emulateMedia({ colorScheme: null });
  await p.evaluate(() => stage.wait("Listening", ""));  // a resize during your turn's fade, then Chief works again: laid out anew
  await p.setViewportSize({ width: 1000, height: 600 });
  await p.evaluate(() => stage.wait("One minute", "x"));
  assert.ok(await p.evaluate(() => Math.abs(document.getElementById("fx").width / innerWidth - Math.min(2, devicePixelRatio)) < .01), "the field fits the new window");
  await p.evaluate(() => stage.wait("Listening", "")); await settled();
  await p.setViewportSize({ width: 800, height: 500 });
  for (const o of [{ chart: "bar", title: "Runs", labels: ["a", "b"], series: [{ name: "s", values: [2, 5] }] },  // ledger rows: the needles take the tracks
    { chart: "bar", stacked: true, title: "Runs", labels: ["a", "b"], series: [{ name: "ok", values: [4, 3] }, { name: "failed", values: [1, 2] }] }]) {  // bars: along their tops
    await p.evaluate(() => stage.wait("One minute", "x")); await p.waitForTimeout(400);
    await p.evaluate(o => stage.chart(o), o);
    assert.equal(await fxNow(), "reveal");
    await p.waitForTimeout(250);
    assert.ok(await ink() > 200, "the needles are on their way to the chart");
    await settled();
  }
  // a line that's only bold, opening a paragraph, is a heading (issue 208 decision 3: the [screen] rule forbids ## headings);
  // bold inside a paragraph, a bold line under another line, and bold with emphasis in it stay as they were
  await p.evaluate(() => stage.text({ md: "**Needs you:**\n- !12\n\n**Working**\n\nIntro\n**not a heading**\n\n**a *mixed* line**" }));
  assert.deepEqual(await p.locator(".doc h2").allTextContents(), ["Needs you", "Working"]);
  assert.equal(await p.locator(".doc p b").count(), 2);
  // live MR status (issue 208 phase 4): the snapshot's refs get a glyph-and-label chip beside their first mention (not in code,
  // a path or the spoken lead); a patch changes a chip in place with nothing else redrawn; a card with the same kind and title
  // changes only what differs; a chip that goes, goes; a ref the snapshot only now knows gets one
  await p.evaluate(() => { stage.wait("Listening", ""); stage.refs({ "!12": { tone: "now", label: "CI running" }, "#34": { tone: "bad", label: "CI failed" } }); });
  await p.evaluate(() => stage.text({ lead: "!12 is close.", md: "- !12 needs a review, see !12 again\n- `!12` in code, scripts/!12 and !12/file in paths\n- #34 failed, !99 unknown" }));
  assert.deepEqual(await p.$$eval(".chip", cs => cs.map(c => [c.dataset.ref, c.className, c.textContent, c.querySelector("svg.tone")?.getAttribute("aria-label") ?? ""])),
    [["!12", "chip now", "CI running", "Now"], ["#34", "chip bad", "CI failed", "Failed"]]);
  assert.equal(await p.locator(".doc .lead .chip, .doc code .chip").count(), 0);
  assert.equal(await p.$eval(".chip[data-ref='!12']", c => c.previousSibling.nodeValue.endsWith("!12")), true);  // right after the ref
  await p.evaluate(() => { document.querySelectorAll(".doc li").forEach((l, i) => l.dataset.mark = "li" + i); stage.patch({ "!12": { tone: "ok", label: "CI passed" }, "#34": null, "!99": { tone: "needs", label: "Needs you" } }); });
  assert.deepEqual(await p.$$eval(".doc li", ls => ls.map(l => l.dataset.mark)), ["li0", "li1", "li2"]);  // nothing redrawn
  assert.deepEqual(await p.$$eval(".chip", cs => cs.map(c => c.dataset.ref + ":" + c.textContent)), ["!12:CI passed", "!99:Needs you"]);
  // a ref still being written isn't chipped as a shorter one (!1 on the way to !12); a held card updated in place lands the field
  await p.evaluate(() => { stage.refs({ "!1": { tone: "bad", label: "CI failed" }, "!12": { tone: "ok", label: "CI passed" } }); stage.wait("x", ""); stage.text({ md: "see !1", live: true }); });
  assert.equal(await p.locator(".chip").count(), 0);
  await p.evaluate(() => stage.text({ md: "see !12 now", live: true }));
  assert.deepEqual(await p.$$eval(".chip", cs => cs.map(c => c.dataset.ref)), ["!12"]);
  await p.evaluate(() => { const c = { kind: "list", title: "Same", items: [{ label: "a" }] }; stage.spec(c); stage.hold("x"); stage.spec(c); });
  await p.waitForTimeout(800);  // the field fades out (or lands) over a few hundred ms
  assert.notEqual(await p.evaluate(() => document.body.dataset.fx), "think");
  await p.evaluate(() => stage.refs({ "!12": { tone: "ok", label: "CI passed" }, "!99": { tone: "needs", label: "Needs you" } }));
  // a stream with chips: settled blocks keep their nodes while it grows
  await p.evaluate(() => { stage.wait("x", ""); stage.text({ md: "First !12 here.", live: true }); document.querySelector(".doc p").dataset.mark = "p1";
    stage.text({ md: "First !12 here.\n\n- more", live: true }); stage.text({ md: "First !12 here.\n\n- more\n- and more", live: true }); });
  assert.equal(await p.getAttribute(".doc p", "data-mark"), "p1");
  assert.equal(await p.locator(".doc p .chip").count(), 1);
  // the same card again (the snapshot moved): rows kept, only the changed cell changes
  const tbl = cells => ({ kind: "table", title: "Board", columns: ["MR", "CI"], rows: cells });
  await p.evaluate(t => { stage.spec(t); document.querySelectorAll("table.grid tbody tr").forEach((r, i) => r._mark = "r" + i); }, tbl([["!12", "running"], ["!99", "passed"]]));
  await p.evaluate(t => stage.spec(t), tbl([["!12", "passed"], ["!99", "passed"]]));
  assert.deepEqual(await p.$$eval("table.grid tbody tr", rs => rs.map(r => r._mark)), ["r0", "r1"]);  // a mark that isn't an attribute: the same nodes
  assert.equal(await p.textContent("table.grid tbody tr:nth-child(1) td:nth-child(2)"), "passed");
  assert.equal(await p.locator("table.grid .chip").count(), 2);
  const cols = () => p.$$eval("table.grid th", ths => ths.map(t => t.getBoundingClientRect().left));
  const still = (a, b, msg) => assert.ok(a.length === b.length && a.every((x, i) => Math.abs(x - b[i]) <= 1), `${msg}: ${JSON.stringify(a)} vs ${JSON.stringify(b)}`);  // sub-pixel rounding aside
  // the first chip a table gets, and its last one going, don't move its columns either
  await p.setViewportSize({ width: 800, height: 720 });
  await p.evaluate(() => { stage.refs({}); stage.spec({ kind: "table", title: "B", columns: ["Workspace", "MR", "Next step to take"], rows: [["a-very-long-workspace-name-here", "!12", "x"]] }); });
  const free = await cols(); await p.evaluate(() => stage.patch({ "!12": { tone: "bad", label: "CI failed" } }));
  still(await cols(), free, "a table's first chip doesn't move its columns");
  await p.evaluate(() => stage.patch({ "!12": null })); still(await cols(), free, "nor does its last one going");
  await p.setViewportSize({ width: 640, height: 720 });
  await p.evaluate(t => { stage.refs({ "!12": { tone: "ok", label: "CI passed" }, "!99": { tone: "needs", label: "Needs you" } }); stage.spec(t); }, tbl([["!12", "passed"], ["!99", "passed"]]));
  const colsBefore = await cols(); await p.evaluate(() => stage.patch({ "!12": { tone: "ok", label: "CI passed, 1 of 2 approvals" } }));
  still(await cols(), colsBefore, "a chip that grows doesn't move the table's columns");
  // a long chip in a tight 4-column table wraps inside its cell instead of bleeding into the next column
  await p.setViewportSize({ width: 640, height: 500 });
  await p.evaluate(() => stage.spec({ kind: "table", title: "Board4", columns: ["Workspace", "MR", "CI", "Next"],
    rows: [["stage-catalog", "!12", "passed", "Needs 1 more approval"]] }));
  assert.equal(await p.evaluate(() => {
    const c = document.querySelector("table.grid .chip").getBoundingClientRect();
    const next = document.querySelector("table.grid tbody tr td:nth-child(3)").getBoundingClientRect();
    return c.right <= next.left;
  }), true, "a long chip stays inside its table cell");
  await p.setViewportSize({ width: 800, height: 500 });
  // holding dissolves a chipped card cleanly into thinking while keeping it in history (chips stay live when stepped back to)
  await p.evaluate(() => { stage.refs({ "!12": { tone: "bad", label: "CI failed" } }); stage.text({ md: "- !12 failed" }); stage.hold("Checking…"); });
  assert.equal(await p.locator("#s.thinking").count(), 1);
  await p.evaluate(() => { stage.back(); });
  assert.equal(await p.textContent("#s .chip"), "CI failed");
  await p.evaluate(() => { stage.forward(); stage.status(""); });
  await p.evaluate(() => stage.refs({ "!12": { tone: "ok", label: "CI passed" }, "!99": { tone: "needs", label: "Needs you" } }));
  await p.evaluate(t => stage.spec(t), { ...tbl([["!12", "passed"]]), title: "Other" });  // another card: drawn fresh
  assert.deepEqual(await p.$$eval("table.grid tbody tr", rs => rs.map(r => r._mark ?? null)), [null]);
  await p.evaluate(() => stage.refs({}));
  assert.equal(await p.locator(".chip").count(), 0);
  // links and options (issue 208 phase 5): a web link is a real link (nothing else is); a linked ref's chip sits after the link;
  // the options are buttons that carry only their index; a new turn's hold takes them away; nothing inline, nothing executes
  await p.evaluate(() => { stage.refs({ "!12": { tone: "ok", label: "CI passed" } }); stage.text({ md: "See [!12](https://gitlab.com/g/p/-/merge_requests/12), [x](javascript:void0), [y](file:///etc/passwd) and [z](mailto:a@b)." }); });
  assert.deepEqual(await p.$$eval("#s a", as => as.map(a => a.getAttribute("href"))), ["https://gitlab.com/g/p/-/merge_requests/12"]);
  assert.equal(await p.$eval("#s a", a => a.nextSibling?.classList?.contains("chip")), true);
  assert.equal(await p.locator("#s a .chip").count(), 0);
  assert.equal(await p.textContent(".doc p"), "See !12CI passed, x, y and z.");
  await p.evaluate(() => stage.options(["Merge it", "<b>Wait</b>", "", "Ask Sam"]));
  assert.deepEqual(await p.$$eval(".options a.option", as => as.map(a => [a.getAttribute("href"), a.textContent])),
    [["greenlight-option:0", "Merge it"], ["greenlight-option:1", "<b>Wait</b>"], ["greenlight-option:3", "Ask Sam"]]);  // the app's index, a blank skipped
  assert.equal(await p.locator(".options b").count(), 0);
  assert.ok(await p.evaluate(() => [...document.querySelectorAll(".options a, #s a")].every(a => ![...a.attributes].some(x => x.name.startsWith("on")))));
  assert.equal(await p.$eval(".options a.option", a => getComputedStyle(a).cursor), "default");  // a button, not a link (§10.2)
  assert.equal(await p.$eval(".options a.option", a => getComputedStyle(a).height), "28px");
  assert.equal(await p.$eval(".options a.option", a => getComputedStyle(a).textDecorationLine), "none");  // a button, not an underlined link
  assert.equal(await p.$eval(".options a.option", a => getComputedStyle(a).color), await p.$eval(".doc p", e => getComputedStyle(e).color));
  await p.evaluate(() => { document.querySelector("#s a:not(.option)")?.remove(); document.activeElement?.blur(); });
  await p.click(".doc p");  // reset sequential focus navigation starting point before .options (blur() alone keeps it at #hist [data-go=back])
  await p.keyboard.press("Tab");  // keyboard focus shows the §10.2 ring
  assert.equal(await p.evaluate(() => document.activeElement.className), "option");
  assert.notEqual(await p.evaluate(() => getComputedStyle(document.activeElement).boxShadow), "none");
  await p.evaluate(() => stage.options(["Only one"])); assert.equal(await p.locator(".options a.option").count(), 1);  // replaced, not added
  await p.evaluate(() => stage.hold("Thinking")); assert.equal(await p.locator(".options").count(), 0);
  await p.evaluate(() => { stage.text({ md: "a" }); stage.options([]); }); assert.equal(await p.locator(".options").count(), 0);
  // a link naming two known refs: both chips after it; an option naming a ref: no chip in the button; a malformed URL: no link
  await p.evaluate(() => { stage.refs({ "!12": { tone: "ok", label: "CI passed" }, "!13": { tone: "bad", label: "CI failed" } });
    stage.text({ md: "[!12 and !13](https://x/12) and [open](https://%)" }); stage.options(["Review !12"]); });
  assert.deepEqual(await p.$$eval(".doc p .chip", cs => cs.map(c => c.dataset.ref)), ["!12", "!13"]);
  assert.equal(await p.$eval(".doc p a", a => a.nextSibling.dataset.ref), "!12");
  assert.equal(await p.locator(".options .chip").count(), 0);
  assert.deepEqual(await p.$$eval(".doc p a", as => as.map(a => a.getAttribute("href"))), ["https://x/12"]);
  // streaming caret stays outside links (even with trailing text); held links mute; html()+options() keeps gutter;
  // narrow wrapped options grow instead of clipping; Phosphor options respond on hover
  await p.evaluate(() => { stage.refs({}); stage.wait("One minute", ""); stage.text({ md: "See [docs](https://x/docs) and more", live: true }); });
  assert.equal(await p.$eval(".doc .caret", c => c.parentElement.tagName), "P");
  await p.evaluate(() => stage.text({ md: "See [docs](https://x/docs)", live: true }));
  assert.equal(await p.$eval(".doc .caret", c => c.parentElement.tagName), "P");
  await p.evaluate(() => { stage.text({ md: "See [docs](https://x/docs)." }); stage.hold("Thinking"); });
  assert.equal(await p.locator("#s.thinking").count(), 1);
  await p.evaluate(() => { stage.back(); });
  assert.equal(await p.getAttribute("#s a", "href"), "https://x/docs");
  await p.evaluate(() => { stage.forward(); });
  await p.evaluate(() => { stage.status(""); stage.html("<p>custom</p>"); stage.options(["Approve", "Skip"]); });
  assert.ok(await p.$eval("#s.frame > .options a.option", a => a.getBoundingClientRect().left >= 19.5 && a.getBoundingClientRect().bottom <= innerHeight - 19.5));
  await p.setViewportSize({ width: 340, height: 520 });
  await p.evaluate(() => { stage.text({ md: "Pick" }); stage.options(["Merge it now and delete the stale branch afterwards once CI is green"]); });
  assert.ok(await p.$eval(".options a.option", a => a.scrollHeight <= a.clientHeight + 2 && a.getBoundingClientRect().height > 28));
  await p.setViewportSize({ width: 640, height: 720 });
  await p.evaluate(() => { document.documentElement.dataset.look = "phosphor"; stage.text({ md: "Pick" }); stage.options(["Merge"]); });
  const phRest = await p.$eval(".options a.option", a => getComputedStyle(a).backgroundColor);
  await p.hover(".options a.option");
  assert.notEqual(await p.$eval(".options a.option", a => getComputedStyle(a).backgroundColor), phRest);
  await p.evaluate(() => { delete document.documentElement.dataset.look; stage.refs({}); });
  // the idle board and card history (issue 208 phase 6): the board in place of Listening, updated in place; the last cards kept
  // as they were, stepped through by "go back" and the buttons, a new card the latest again; the board isn't a card
  const q = await b.newPage(); await q.setViewportSize({ width: 640, height: 720 });
  await q.goto("file://" + require("path").join(__dirname, "../app/stage.html"));  // a fresh page: its own history
  const brd = rows => ({ kind: "board", title: "", sections: [{ label: "Needs you", tone: "needs", rows }, { label: "Working", tone: "now", rows: [{ ref: "!7", title: "retry", age: "2h", why: "CI running" }] }] });
  await q.evaluate(b => { stage.refs({}); stage.wait("Listening", ""); stage.spec(b); }, brd([{ ref: "!5", title: "decode fix", age: "3h", why: "review it" }]));
  assert.deepEqual(await q.$$eval(".bhead", hs => hs.map(h => [h.textContent, h.querySelector("svg.tone")?.getAttribute("aria-label")])), [["Needs you", "Needs you"], ["Working", "Now"]]);
  assert.deepEqual(await q.$$eval("ul.board li", ls => ls.map(l => l.textContent)), ["!5decode fix3hreview it", "!7retry2hCI running"]);
  assert.equal(await q.locator("#s.board h1").count(), 0);
  await q.evaluate(() => document.querySelectorAll("ul.board li").forEach((l, i) => l._m = i));
  await q.evaluate(b => stage.spec(b), brd([{ ref: "!5", title: "decode fix", age: "4h", why: "review it" }]));  // the next snapshot
  assert.deepEqual(await q.$$eval("ul.board li", ls => ls.map(l => l._m)), [0, 1]);  // in place
  assert.equal(await q.textContent("ul.board li time"), "4h");
  assert.equal(await q.isVisible("#hist"), false);  // the board isn't a card
  // three cards, then back twice and forward: each exactly as it was; a new card returns to the latest
  await q.evaluate(() => { stage.text({ lead: "One.", md: "- a" }); document.getElementById("s")._id = 1;
    stage.text({ lead: "Two.", md: "- b", live: true }); stage.text({ lead: "Two.", md: "- b\n- c" }); document.getElementById("s")._id = 2;
    stage.spec({ kind: "list", title: "Three", items: [{ label: "x" }] }); stage.options(["Yes", "No"]); document.getElementById("s")._id = 3; });
  assert.ok(await q.isVisible("#hist"));
  assert.equal(await q.textContent("#hist .hn"), "3 of 3");
  assert.ok(await q.isVisible("#hist .hh"));  // "say go back": on the latest only
  await q.evaluate(() => stage.back());
  assert.equal(await q.evaluate(() => document.getElementById("s")._id), 2);  // the same element: exactly as it was
  assert.equal(await q.textContent("#s.doc"), "Two.bc");
  assert.equal(await q.locator("#s .caret").count(), 0);
  assert.equal(await q.textContent("#hist .hn"), "2 of 3");
  assert.equal(await q.isVisible("#hist .hh"), false);
  await q.click("#hist [data-go=back]");  // the button does the same
  assert.equal(await q.evaluate(() => document.getElementById("s")._id), 1);
  assert.ok(await q.$eval("#hist [data-go=back]", b => b.disabled));
  await q.click("#hist [data-go=forward]"); await q.click("#hist [data-go=forward]");
  assert.equal(await q.evaluate(() => document.getElementById("s")._id), 3);
  assert.ok(await q.isVisible(".options"));  // the latest card's options are live again
  await q.evaluate(() => stage.back()); assert.equal(await q.isVisible(".options"), false);  // an older card's aren't (body.past)
  assert.equal(await q.$eval("#s", e => getComputedStyle(e, "::before").content), '"Earlier"');  // and it says it's an earlier card
  await q.evaluate(() => stage.spec({ kind: "list", title: "Four", items: [{ label: "y" }] }));  // a new card: the latest
  assert.equal(await q.textContent("#hist .hn"), "4 of 4");
  // from the board, back shows the latest card and forward returns to the board
  await q.evaluate(b => { stage.spec(b); }, brd([{ ref: "!5", title: "decode fix", age: "4h", why: "review it" }]));
  assert.equal(await q.textContent("#s h1"), "Four");  // the board never draws over a card
  await q.evaluate(b => { stage.wait("Listening", ""); stage.spec(b); }, brd([{ ref: "!5", title: "decode fix", age: "4h", why: "review it" }]));  // idle again
  await q.evaluate(() => stage.back()); assert.equal(await q.textContent("#s h1"), "Four");
  await q.evaluate(() => stage.forward()); assert.equal(await q.locator("#s.board").count(), 1);
  // review fixes: a board snapshot while you're on an earlier card updates the board behind it, not the card; a new card with the
  // same kind and title as the earlier card you're on is a new card; going back mid-stream doesn't split the stream; a restored
  // card's chips are today's; a new turn strips every earlier card's options; one card and the board: forward still works
  const q2 = await b.newPage(); await q2.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
  const brd2 = why => ({ kind: "board", title: "", sections: [{ label: "Needs you", tone: "needs", rows: [{ ref: "!5", title: "t", age: "1h", why }] }] });
  await q2.evaluate(b => { stage.text({ lead: "A.", md: "- a" }); stage.options(["Yes", "No"]); stage.wait("Listening", ""); stage.spec(b); }, brd2("first"));
  assert.equal(await q2.isVisible("#hist"), false);  // on the board: no history bar
  await q2.evaluate(() => stage.back());
  assert.equal(await q2.textContent("#s .lead"), "A."); assert.ok(await q2.isVisible("#hist"));
  await q2.evaluate(b => stage.spec(b), brd2("second"));  // the next snapshot
  assert.equal(await q2.textContent("#s .lead"), "A.");  // the card you went back to stays
  await q2.evaluate(() => stage.forward()); assert.equal(await q2.textContent("#s .bwhy"), "second");  // the board, up to date
  await q2.evaluate(() => { stage.spec({ kind: "list", title: "Same", items: [{ label: "old" }] }); stage.text({ lead: "B.", md: "x" }); stage.back(); stage.spec({ kind: "list", title: "Same", items: [{ label: "new" }] }); });
  assert.deepEqual(await q2.evaluate(() => [document.querySelector("#s li").textContent, document.querySelector("#hist .hn").textContent]), ["new", "4 of 4"]);
  await q2.evaluate(() => { stage.back(); stage.back(); });
  assert.equal(await q2.textContent("#s li"), "old");  // the earlier card as it was
  await q2.evaluate(() => { stage.forward(); stage.forward(); stage.text({ lead: "S.", md: "- s1", live: true }); stage.back(); stage.text({ lead: "S.", md: "- s1\n- s2", live: true }); stage.text({ lead: "S.", md: "- s1\n- s2\n- s3" }); stage.forward(); });
  assert.equal(await q2.textContent("#s.doc"), "S.s1s2s3");  // one card, the whole stream
  assert.equal(await q2.evaluate(() => document.querySelector("#hist .hn").textContent), "5 of 5");
  await q2.evaluate(() => { stage.refs({ "!5": { tone: "now", label: "CI running" } }); stage.text({ lead: "C.", md: "- !5" }); stage.text({ lead: "D.", md: "x" });
    stage.patch({ "!5": { tone: "ok", label: "CI passed" } }); stage.back(); });
  assert.equal(await q2.textContent("#s .chip"), "CI passed");  // a restored card shows today's status
  await q2.evaluate(() => { stage.forward(); stage.options(["Merge it"]); stage.hold("x"); stage.back(); });
  assert.equal(await q2.locator(".options").count(), 0);  // a new turn: no earlier card keeps its options
  // a stream a card was drawn over ends as it got (no caret, not streaming), and later text is a new card
  await q2.evaluate(() => { stage.text({ lead: "S2.", md: "- a", live: true }); stage.spec({ kind: "list", title: "X", items: [{ label: "x" }] }); stage.back(); });
  assert.deepEqual(await q2.evaluate(() => [document.getElementById("s").className, document.querySelectorAll("#s .caret").length]), ["doc", 0]);
  await q2.evaluate(() => stage.text({ lead: "NEW.", md: "- new" }));
  await q2.evaluate(() => { stage.back(); stage.back(); }); assert.equal(await q2.textContent("#s .lead"), "S2.");  // kept as it was
  // the board emptying while you're on an earlier card: Listening goes behind the card, the card stays
  await q2.evaluate(b => { stage.forward(); stage.forward(); stage.wait("Listening", ""); stage.spec(b); stage.back(); stage.idle("Listening", "Say something"); }, brd2("z"));
  assert.equal(await q2.textContent("#s .lead"), "NEW.");
  await q2.evaluate(() => stage.forward()); assert.equal(await q2.textContent("#s h1"), "Listening");
  const q3 = await b.newPage(); await q3.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
  await q3.evaluate(b => { stage.text({ lead: "Only.", md: "x" }); stage.wait("Listening", ""); stage.spec(b); stage.back(); }, brd2("w"));
  assert.ok(await q3.isVisible("#hist")); assert.equal(await q3.$eval("#hist [data-go=forward]", b => b.disabled), false);
  await q3.evaluate(() => stage.forward()); assert.equal(await q3.locator("#s.board").count(), 1);
  // holding from the idle board scatters cleanly into thinking (or skeleton with motion off; never "Last answer" over the board)
  await q3.evaluate(() => stage.hold("Looking up !5"));
  assert.equal(await q3.locator("#s.thinking").count(), 1);
  assert.equal(await q3.locator("#s.board.held").count(), 0);
  await q3.evaluate(() => { document.documentElement.dataset.motion = "off"; stage.hold("Looking up !5"); });
  assert.equal(await q3.locator("#s.skeleton .skel").count(), 1);
  await q3.evaluate(() => { document.documentElement.dataset.motion = "on"; });
  // going back mid-stream, then starting a new turn (hold): ends the off-screen stream so the next stream renders on screen
  await q3.evaluate(() => { stage.status(""); stage.text({ lead: "P1.", md: "first" }); stage.text({ lead: "P2.", md: "- half", live: true });
    stage.back(); stage.hold("Next turn"); stage.text({ lead: "P3.", md: "fresh", live: true }); });
  assert.equal(await q3.textContent("#s .lead"), "P3.");
  assert.equal(await q3.locator("#s.doc.streaming:not(.held)").count(), 1);
  await q3.evaluate(() => { stage.back(); }); assert.equal(await q3.textContent("#s .lead"), "P2.");  // P2 kept as it got, no caret
  assert.equal(await q3.locator("#s .caret").count(), 0);
  // going back mid-stream while the stream finishes and gets options: options attach to the latest card, not the earlier one
  await q3.evaluate(() => { stage.forward(); stage.text({ lead: "P3.", md: "done" }); stage.text({ lead: "P4.", md: "- a", live: true });
    stage.back(); stage.text({ lead: "P4.", md: "- a\n- b" }); stage.options(["Merge", "Wait"]); });
  assert.equal(await q3.locator("#s .options").count(), 0);
  await q3.evaluate(() => stage.forward()); assert.equal(await q3.locator("#s .options a.option").count(), 2);
  // a ref that enters REFS after a card was drawn gets its chip when you navigate back to that card
  await q3.evaluate(() => { stage.refs({}); stage.text({ lead: "R1.", md: "- Check !77" }); stage.text({ lead: "R2.", md: "other" });
    stage.patch({ "!77": { tone: "ok", label: "CI passed" } }); stage.back(); });
  assert.equal(await q3.textContent("#s .chip"), "CI passed");
  // #hist reserves bottom padding so scrolled-to-bottom options stay clear of the history bar (with and without #status)
  await q3.setViewportSize({ width: 460, height: 320 });
  await q3.evaluate(() => { stage.text({ lead: "Tall.", md: Array.from({ length: 14 }, (_, i) => `- item ${i} long detail text`).join("\n") });
    stage.options(["Merge it", "Rebase first", "Ask reviewer"]); window.scrollTo(0, 9999); document.body.scrollTop = 9999; });
  for (const st of ["", "Running checks"]) {
    await q3.evaluate(s => { stage.status(s); window.scrollTo(0, 9999); document.body.scrollTop = 9999; }, st);
    assert.ok(await q3.evaluate(() => document.querySelector(".options").getBoundingClientRect().bottom <= document.getElementById("hist").getBoundingClientRect().top + 1),
      `options stay above #hist (status=${JSON.stringify(st)})`);
  }
  await q3.evaluate(() => stage.status(""));
  for (let i = 0; i < 8; i++) await q.evaluate(n => stage.spec({ kind: "list", title: "C" + n, items: [] }), i);  // only the last few are kept
  assert.equal(await q.textContent("#hist .hn"), "6 of 6");
  assert.ok(await q.evaluate(() => ![...document.querySelectorAll("#hist button")].some(b => [...b.attributes].some(a => a.name.startsWith("on")))));
  // typed chat's canvas (issue 208 phase 7) is the same page: no voice hint, no reactive voice field, and #hist never overlaps card content
  const cv = await b.newPage(); await cv.setViewportSize({ width: 340, height: 280 });
  await cv.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
  await cv.evaluate(() => { document.body.dataset.surface = "canvas"; stage.voice("listen", 0.8); stage.text({ md: "| a |\n|---|\n| 1 |" }); stage.text({ md: "| MR | Status | Action |\n|---|---|---|\n| !12 | ok | Merge now |\n| !13 | red | Fix lint failure |" }); });
  assert.equal(await cv.evaluate(() => document.body.dataset.fx), undefined, "typed chat canvas ignores live voice ambient state");
  assert.ok(await cv.isVisible("#hist")); assert.equal(await cv.isVisible("#hist .hh"), false);
  const cvFit = await cv.evaluate(() => { const s = document.getElementById("s"), t = s.getBoundingClientRect().top, p = parseFloat(getComputedStyle(s).paddingBottom) || 24;
    return Math.min(280, Math.max(96, Math.ceil([...s.children].reduce((a, e) => Math.max(a, e.getBoundingClientRect().bottom - t), 0) + p))); });
  await cv.setViewportSize({ width: 340, height: cvFit });
  assert.ok(await cv.evaluate(() => { const h = document.getElementById("hist").getBoundingClientRect();
    return [...document.querySelectorAll("#s td")].every(td => td.getBoundingClientRect().bottom <= h.top); }), "history bar clears the last table row on the canvas");
  // BUG-UI-7: stage.forward() back to liveEl (idle board) refreshes .chip nodes from REFS
  const q4 = await b.newPage(); await q4.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
  await q4.evaluate(() => {
    stage.refs({ "!5": { tone: "now", label: "CI running" }, "!6": { tone: "bad", label: "CI failed" } });
    stage.text({ lead: "Card 1.", md: "- note" });
    stage.wait("Listening", "");
    stage.spec({ kind: "board", title: "", sections: [{ label: "Needs you", tone: "needs", rows: [
      { ref: "!5", title: "a", age: "1h", why: "w1" },
      { ref: "!6", title: "b", age: "2h", why: "w2" },
      { ref: "!7", title: "c", age: "3h", why: "w3" },
    ] }] });
    stage.back();
    stage.patch({ "!5": { tone: "ok", label: "CI passed" }, "!6": null, "!7": { tone: "needs", label: "Needs you" } });
    stage.forward();
  });
  assert.deepEqual(await q4.$$eval("#s.board .chip", cs => cs.map(c => c.dataset.ref + ":" + c.textContent)),
    ["!5:CI passed", "!7:Needs you"], "forward() to liveEl board refreshes updated/removed/new chips from REFS");
  // BUG-UI-9: toggling reduced motion / data-motion=off clears fx immediately without a 200ms fade-out
  await q4.evaluate(() => { document.documentElement.dataset.motion = "on"; stage.wait("One minute", "Working"); });
  await q4.waitForTimeout(350);
  assert.equal(await q4.evaluate(() => document.body.dataset.fx), "think");
  await q4.evaluate(() => { document.documentElement.dataset.motion = "off"; stage.wait("Listening", ""); });
  assert.equal(await q4.evaluate(() => document.body.dataset.fx), undefined, "fx clears immediately when motion is off");
  assert.equal(await q4.evaluate(() => {
    const c = document.getElementById("fx"), px = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
    let n = 0; for (let i = 3; i < px.length; i += 4) if (px[i] > 0) n++; return n;
  }), 0, "canvas has zero inked pixels immediately after stop under motion=off");
  await q4.evaluate(() => { document.documentElement.dataset.motion = "on"; stage.wait("One minute", "Working"); });
  await q4.waitForTimeout(350);
  await q4.emulateMedia({ reducedMotion: "reduce" });
  await q4.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));  // deterministic rAF tick: frame() calls stop() which clears immediately
  assert.equal(await q4.evaluate(() => document.body.dataset.fx), undefined, "reduced-motion clears fx immediately on next frame");
  await q4.emulateMedia({ reducedMotion: "no-preference" });
  // BUG-UI-10: stage.html(null/undefined) must not inject literal "null"/"undefined"
  for (const val of [null, undefined]) {
    await q4.evaluate(v => stage.html(v), val);
    const srcdoc = await q4.getAttribute("#s iframe", "srcdoc");
    assert.ok(!srcdoc.endsWith("null") && !srcdoc.endsWith("undefined"), `stage.html(${val}) leaked literal string into srcdoc`);
  }
  // Working tone rings spin on cards as well as the status bar, and stop under reduced motion
  await q4.evaluate(() => {
    stage.spec({ title: "Active", kind: "list", items: [{ label: "Build", tone: "now" }] });
    stage.status("Running checks");
  });
  assert.equal(await q4.$eval(".now svg.tone", e => getComputedStyle(e).animationName), "spin");
  assert.equal(await q4.$eval("#status svg.tone", e => getComputedStyle(e).animationName), "spin");
  await q4.emulateMedia({ reducedMotion: "reduce" });
  assert.equal(await q4.$eval(".now svg.tone", e => getComputedStyle(e).animationName), "none");
  assert.equal(await q4.$eval("#status svg.tone", e => getComputedStyle(e).animationName), "none");
  await q4.emulateMedia({ reducedMotion: "no-preference" });
  await q4.close();
  // Workspace links (feature #14): MR chips, board rows, table rows and a diff's files link to greenlight-ws:<index>, an index
  // into the app's own list looked up from what the card shows (never an index a spec names), with quiet Basement and attach
  // actions on board rows; no inline handlers anywhere, the CSP untouched, and anything malformed dropped.
  const w = await b.newPage();
  await w.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
  const csp = await w.getAttribute('meta[http-equiv="Content-Security-Policy"]', "content");
  assert.match(csp, /default-src 'none'/); assert.match(csp, /form-action 'none'/);
  await w.evaluate(() => { stage.refs({ "!12": { tone: "bad", label: "CI failed" }, "!13": { tone: "ok", label: "Approved" } });
    stage.targets({ "!12": 3, "proj/auth-login": 3, "billing": 7, "!13": 7, "x": -1, "y": 1.5, "z": "4", "big": 9999, "__proto__": 2 }); });
  assert.deepEqual(await w.evaluate(() => Object.keys(WS).sort()), ["!12", "!13", "billing", "proj/auth-login"]);  // only small whole numbers
  // chips: the MR's workspace
  await w.evaluate(() => stage.text({ md: "Look at !12 and !13, and !99 too." }));
  assert.deepEqual(await w.$$eval("#s a.chip", as => as.map(a => [a.getAttribute("href"), a.getAttribute("aria-label")])),
    [["greenlight-ws:3", "Open !12: CI failed"], ["greenlight-ws:7", "Open !13: Approved"]]);
  await w.evaluate(() => stage.targets({ "!13": 7 }));  // the map changes: chips relink in place
  assert.deepEqual(await w.$$eval("#s .chip", cs => cs.map(c => [c.tagName, c.getAttribute("href")])), [["SPAN", null], ["A", "greenlight-ws:7"]]);
  await w.evaluate(() => stage.targets({ "!12": 3, "proj/auth-login": 3, "billing": 7, "!13": 7 }));
  // the idle board: the ref is the link, the whole row its target, with the row's actions
  await w.evaluate(() => { stage.wait("Listening", ""); stage.spec({ kind: "board", title: "", sections: [{ label: "Needs you", tone: "needs",
    rows: [{ ref: "!12", title: "auth fix", age: "3h", why: "CI failed", ws: 5 }, { ref: "!88", title: "unknown", age: "1d", why: "" }] }] }); });
  assert.deepEqual(await w.$$eval("ul.board li", ls => ls.map(l => [...l.querySelectorAll("a")].map(a => a.getAttribute("href")))),
    [["greenlight-ws:3", "greenlight-ws:3", "greenlight-basement:3", "greenlight-attach:3"], []]);  // the spec's own `ws` is ignored
  assert.equal(await w.getAttribute("ul.board li a.ws", "aria-label"), "Open !12: auth fix");
  assert.deepEqual(await w.$$eval("ul.board .wsa", as => as.map(a => a.getAttribute("aria-label"))), ["Open in the Basement: !12", "Attach to the chat: !12"]);
  assert.equal(await w.locator("ul.board .wsa svg[data-icon=terminal]").count(), 1);  // the shared icon set
  assert.equal(await w.$eval("ul.board li .wsact", e => getComputedStyle(e).opacity), "0");  // quiet until hover or focus
  { const r = await w.$eval("ul.board li .bwhy", e => { const b = e.getBoundingClientRect(); return [b.left + 4, b.top + b.height / 2]; });
    await w.mouse.move(r[0], r[1]); }  // anywhere on the row (the stretched link covers it)
  assert.equal(await w.$eval("ul.board li .wsact", e => getComputedStyle(e).opacity), "1");
  assert.equal(await w.evaluate(() => { const r = document.querySelector("ul.board li .bwhy").getBoundingClientRect();
    return document.elementFromPoint(r.left + 4, r.top + r.height / 2).closest("a")?.getAttribute("href"); }), "greenlight-ws:3");  // the row is the target
  await w.mouse.move(0, 0); await w.focus("ul.board .wsa");
  assert.equal(await w.$eval("ul.board li .wsact", e => getComputedStyle(e).opacity), "1");  // and keyboard focus shows them
  assert.notEqual(await w.$eval("ul.board .wsa", e => getComputedStyle(e).boxShadow), "none");  // with the ring
  // dwim's table: the cell naming a workspace is the link; a markdown table too
  await w.evaluate(() => stage.spec({ kind: "table", title: "2 workspaces", columns: ["Workspace", "MR", "Next"],
    rows: [["proj/auth-login", "!12", "fix CI"], ["nobody", "—", "x"], ["other", "billing", "y"]] }));
  assert.deepEqual(await w.$$eval("table.grid tbody tr", rs => rs.map(r => r.querySelector("a.ws")?.getAttribute("href") ?? null)), ["greenlight-ws:3", null, "greenlight-ws:7"]);
  assert.equal(await w.locator("table.grid tbody tr:first-child td:first-child a.ws").textContent(), "proj/auth-login");
  assert.equal(await w.getAttribute("table.grid tbody tr:first-child a.chip", "href"), "greenlight-ws:3");  // its MR's chip too
  assert.equal(await w.evaluate(() => { const r = document.querySelector("table.grid tbody tr td:nth-child(3)").getBoundingClientRect();
    return document.elementFromPoint(r.left + 2, r.top + r.height / 2).closest("a")?.getAttribute("href"); }), "greenlight-ws:3");
  await w.evaluate(() => stage.text({ md: "| Name | Status |\n|---|---|\n| `billing` | [PR](https://x/pr) |\n| [billing](https://x/y) | linked |\n| plain | — |" }));
  assert.deepEqual(await w.$$eval("table.grid tbody tr", rs => rs.map(r => r.querySelector("a")?.getAttribute("href") ?? null)),
    ["greenlight-ws:7", "https://x/y", null]);  // a web link stays a web link, never nested
  assert.equal(await w.locator("table.grid tbody tr:first-child a.ws code").textContent(), "billing");
  assert.equal(await w.evaluate(() => { const r = document.querySelector('table.grid tbody tr:first-child a[href="https://x/pr"]').getBoundingClientRect();
    return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2).closest("a")?.getAttribute("href"); }), "https://x/pr");  // another cell's web link stays above the stretched row link
  // a diff's files: its workspace, by the name it's under
  await w.evaluate(() => stage.spec({ kind: "diff", eyebrow: "proj/auth-login", title: "2 files", files: [{ path: "a.py", add: 3, del: 1 }, { path: "b.js", add: 0, del: 2 }] }));
  assert.deepEqual(await w.$$eval(".diff a.ws", as => as.map(a => [a.getAttribute("href"), a.textContent, a.getAttribute("aria-label")])),
    [["greenlight-ws:3", "a.py", "Open proj/auth-login: a.py"], ["greenlight-ws:3", "b.js", "Open proj/auth-login: b.js"]]);
  await w.evaluate(() => stage.spec({ kind: "diff", eyebrow: "someone else", title: "1 file", files: [{ path: "c.py", add: 1, del: 0 }] }));
  assert.equal(await w.locator(".diff a").count(), 0);
  // a hostile spec can't make one: names it shows aren't in the map, and markup stays text
  await w.evaluate(() => stage.spec({ kind: "table", title: "t", columns: ["A"], rows: [['<a href="greenlight-ws:1" onclick="x()">x</a>'], ["greenlight-ws:2"]] }));
  assert.equal(await w.locator("#s a").count(), 0);
  // every link the stage draws is one of the four schemes with a bounded index, or http(s); no element carries an inline handler
  await w.evaluate(() => { stage.wait("Listening", ""); stage.spec({ kind: "board", title: "", sections: [{ label: "Working", tone: "now", rows: [{ ref: "billing", title: "t", age: "", why: "" }] }] }); stage.options(["Merge it"]); });
  assert.ok(await w.evaluate(() => [...document.querySelectorAll("a")].every(a => /^(greenlight-(ws|basement|attach|option):\d{1,3}|https?:\/\/.+)$/.test(a.getAttribute("href")))));
  assert.equal(await w.evaluate(() => [...document.querySelectorAll("*")].filter(e => [...e.attributes].some(x => /^on/i.test(x.name))).length), 0);
  assert.equal(await w.evaluate(() => typeof window.webkit), "undefined");  // no message handlers: nothing on the stage can reach the app
  // keyboard: Tab reaches the board's link and actions in order (WebKit, as Safari, tabs to links with ⌥Tab)
  await w.evaluate(() => document.activeElement?.blur());
  const order = [], tab = ENGINE === "webkit" ? "Alt+Tab" : "Tab";
  for (let i = 0; i < 4; i++) { await w.keyboard.press(tab); order.push(await w.evaluate(() => document.activeElement?.getAttribute("href"))); }
  assert.deepEqual(order, ["greenlight-ws:7", "greenlight-basement:7", "greenlight-attach:7", "greenlight-option:0"]);
  await w.close();
  // Settings ▸ Thinking visual: each choice draws while Chief works; an unknown id is still a visual; #preview=<id> draws one alone
  const inked = pg => pg.evaluate(() => { const c = document.getElementById("fx"), d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
    let n = 0, h = 0; for (let i = 3; i < d.length; i += 4) if (d[i]) { n++; h = (h * 31 + i + d[i]) % 1e9; } return [n, h]; });
  const qv = await b.newPage(); await qv.setViewportSize({ width: 640, height: 400 });
  await qv.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
  const seen = new Set();
  for (const id of ["phyllotaxis", "murmuration", "sieve", "contour", "flow", "bogus", "constructor"]) {
    await qv.evaluate(v => { document.documentElement.dataset.visual = v; stage.voice("off", 0); stage.hold("Working"); }, id);
    await qv.waitForFunction(() => document.body.dataset.fx === "think");
    await qv.waitForTimeout(400);
    const [n, h] = await inked(qv); assert.ok(n > 50, `${id} draws on the stage (${n} px)`); seen.add(h);
  }
  assert.ok(seen.size >= 5, "each visual draws its own picture");
  // regression: a full-height reply card's floorY must NOT stay cut out of the next turn's thinking visual
  await qv.evaluate(() => {
    document.documentElement.dataset.visual = "phyllotaxis";
    stage.html("<div>" + "<p>Full-height reply content</p>".repeat(30) + "</div>");
  });
  await qv.waitForTimeout(200);
  await qv.evaluate(() => { stage.voice("listen", 0); });
  await qv.waitForTimeout(200);
  await qv.evaluate(() => { stage.hold("Next turn"); });
  await qv.waitForFunction(() => document.body.dataset.fx === "think");
  await qv.waitForTimeout(400);
  const [afterFullN] = await inked(qv);
  assert.ok(afterFullN > 50, `thinking visual draws after a full-height card (${afterFullN} px)`);
  await qv.evaluate(() => { document.documentElement.dataset.visual = "flow"; stage.wait("One minute", "Looking at your MRs"); });
  await qv.waitForTimeout(600);
  assert.equal(await qv.evaluate(() => { const g = document.createRange(); g.selectNodeContents(document.querySelector("#s h1").firstChild); const r = g.getBoundingClientRect(), c = document.getElementById("fx"), k = c.width / innerWidth;
    const d = c.getContext("2d").getImageData(r.left * k, r.top * k, r.width * k, r.height * k).data; let n = 0; for (let i = 3; i < d.length; i += 4) n += d[i] > 0; return n; }), 0,
    "the visual keeps clear of a wait card's words");
  await qv.close();
  for (const [id, reduce, stillFlag] of [["sieve", false, false], ["contour", true, false], ["flow", false, true]]) {
    const pv = await b.newPage(); await pv.setViewportSize({ width: 96, height: 64 });
    if (reduce) await pv.emulateMedia({ reducedMotion: "reduce" });
    await pv.goto("file://" + require("path").join(__dirname, "../app/stage.html") + "#preview=" + id + (stillFlag ? "&still=1" : ""));
    await pv.waitForTimeout(300);
    assert.equal(await pv.evaluate(() => document.body.dataset.preview), id);
    assert.equal(await pv.$eval("#s", e => getComputedStyle(e).display), "none", "a preview is the visual alone");
    const [n1, h1] = await inked(pv);
    assert.ok(n1 > 20, `preview ${id} draws${reduce || stillFlag ? " a still frame" : ""}`);
    if (reduce || stillFlag) {
      await pv.waitForTimeout(200);
      const [, h2] = await inked(pv);
      assert.equal(h2, h1, `preview ${id} stays frozen when still`);
    } else {
      await pv.evaluate(() => { location.hash = "#preview=sieve&still=1"; });
      await pv.waitForTimeout(100);
      const [, hf1] = await inked(pv);
      await pv.waitForTimeout(200);
      const [, hf2] = await inked(pv);
      assert.equal(hf2, hf1, "preview freezes on hashchange to &still=1");
    }
    await pv.close();
  }
  // a card enters once, and moving in never overflows the stage: with always-on scrollbars that flashed one and moved the
  // card's links under a click. Measured at each entrance's first frame, where it's furthest out
  {
    const q = await b.newPage({ viewport: { width: 391, height: 600 } });
    await q.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
    // the boot Listening card counts as entered (reading its style applies that now): finish() isn't enough, the longer duration
    // below puts a finished entrance back in play, and its second start could land in the first check's entries
    await q.evaluate(() => { const s = document.getElementById("s"); s.dataset.anim = "done"; getComputedStyle(s).animationName;
      for (const d of ["fast", "base"]) document.documentElement.style.setProperty("--ds-duration-" + d, "20s");
      window.holdEntries = false;
      document.addEventListener("animationstart", e => { if (e.target.id !== "s") return;
        const a = e.target.getAnimations().find(x => x.animationName === e.animationName), d = document.scrollingElement;
        if (a) a.currentTime = 0;
        window.entries.push([e.animationName, d.scrollWidth - d.clientWidth, d.scrollHeight - d.clientHeight, getComputedStyle(document.body).overflowX]);
        if (!window.holdEntries && a) a.finish(); }, true); });
    const card = t => () => q.evaluate(title => stage.spec({ title, kind: "list", items: [{ label: "a" }] }), t);
    const enters = async (what, want, run, wantOx = "visible") => {
      await q.evaluate(() => { window.entries = []; });
      await run();
      await q.waitForFunction(() => window.entries.length);
      await q.waitForTimeout(250);  // past a second entrance, if there were one
      assert.deepEqual(await q.evaluate(() => window.entries), [[want, 0, 0, wantOx]], what);
    };
    await enters("a card", "fade", card("one"));
    await enters("a card over a card", "fade", card("two"));
    await enters("one-shot text over a card", "fade", () => q.evaluate(() => stage.text({ md: "One shot." })));
    await enters("back via #hist button", "slideBack", () => q.click("#hist [data-go=back]"));
    await enters("forward via #hist button", "slideFwd", () => q.click("#hist [data-go=forward]"), "clip");
    assert.equal(await q.$eval("body", e => getComputedStyle(e).overflowX), "visible", "sideways clip clears once slide-fwd ends");
    await enters("a stream, drawn cold", "in", () => q.evaluate(() => stage.text({ md: "Hello there.", live: true })));
    await q.evaluate(() => { window.entries = []; stage.text({ md: "Hello there. Done." }); });
    await q.waitForTimeout(300);
    assert.deepEqual(await q.evaluate(() => window.entries), [], "a cold stream's end doesn't bring its card in again");
    // emerging stream: child .fresh animationend never cuts the card's fade short (e.target === el), and ending mid-emerge enters once
    await q.evaluate(() => { stage.hold("Working"); });
    await q.waitForFunction(() => document.body.dataset.fx === "think");
    await q.waitForTimeout(250);
    await q.evaluate(() => { window.entries = []; window.holdEntries = true; stage.text({ md: "First line", live: true }); });
    await q.waitForFunction(() => window.entries.length === 1);
    await q.evaluate(() => { stage.text({ md: "First line\n\nSecond line", live: true }); });
    const childEnded = await q.evaluate(() => new Promise(resolve => {
      const s = document.getElementById("s"), f = s.querySelector(".fresh"), anims = f.getAnimations();
      if (!anims.length) return resolve(false);
      s.addEventListener("animationend", function onEnd(e) { if (e.target === f) { s.removeEventListener("animationend", onEnd); resolve(true); } });
      anims.forEach(x => x.finish());
    }));
    assert.equal(childEnded, true, "child .fresh animationend bubbled to #s");
    assert.equal(await q.evaluate(() => document.getElementById("s").dataset.anim), "emerge", "child .fresh animationend leaves card emerge running");
    await q.evaluate(() => { stage.text({ md: "First line\n\nSecond line done." }); });  // stream ends while emerge is still running
    await q.evaluate(() => { window.holdEntries = false; document.getElementById("s").getAnimations().forEach(x => x.finish()); });
    await q.waitForTimeout(250);
    assert.deepEqual(await q.evaluate(() => window.entries), [["fade", 0, 0, "visible"]], "a stream ending mid-emerge enters once");
    // emerging stream whose fade completes (data-anim=done) before the stream ends never replays the rise
    await q.evaluate(() => { stage.hold("Working again"); });
    await q.waitForFunction(() => document.body.dataset.fx === "think");
    await q.waitForTimeout(250);
    await enters("emerging stream", "fade", () => q.evaluate(() => stage.text({ md: "Still streaming", live: true })));
    assert.equal(await q.evaluate(() => document.getElementById("s").dataset.anim), "done");
    await q.evaluate(() => { window.entries = []; stage.text({ md: "Finished after emerge." }); });
    await q.waitForTimeout(250);
    assert.deepEqual(await q.evaluate(() => window.entries), [], "a stream ending after emerge doesn't bring its card in again");
    await q.evaluate(() => stage.status(""));
    // frame and status cards sized by window height with zero overflow in default and phosphor looks
    await enters("frame card", "fade", () => q.evaluate(() => stage.html("<p>embedded</p>")));
    assert.ok(await q.evaluate(() => Math.abs(document.getElementById("s").getBoundingClientRect().height - innerHeight) <= 1
      && Math.abs(document.querySelector("#s iframe").getBoundingClientRect().height - innerHeight) <= 1), "frame card and iframe fill window height");
    await q.evaluate(() => { stage.status("Running checks"); document.getElementById("status").getAnimations().forEach(x => x.finish()); });
    for (const look of [null, "phosphor"]) {
      await q.evaluate(l => { if (l) document.documentElement.dataset.look = l; else delete document.documentElement.dataset.look; }, look);
      assert.ok(await q.evaluate(() => {
        const s = document.getElementById("s"), ifr = s.querySelector("iframe"), st = document.getElementById("status"), d = document.scrollingElement;
        return s.getBoundingClientRect().bottom <= st.getBoundingClientRect().top + 1
          && ifr.getBoundingClientRect().bottom <= st.getBoundingClientRect().top + 1
          && ifr.getBoundingClientRect().height > 400
          && d.scrollHeight === d.clientHeight;
      }), `frame card and iframe fit above settled strip (${look || "default"})`);
    }
    // overflowing options on a frame card in a short window remain reachable by scrolling, both without and with status
    await q.evaluate(() => { delete document.documentElement.dataset.look; stage.status(""); });
    await q.setViewportSize({ width: 320, height: 140 });
    await q.evaluate(() => { stage.html("<p>embedded</p>"); stage.options(Array.from({ length: 6 }, (_, i) => `Option ${i} with a longer label to wrap`)); });
    await q.evaluate(() => document.getElementById("s").getAnimations({ subtree: true }).forEach(x => x.finish()));
    for (const st of ["", "Running checks"]) {
      await q.evaluate(s => { stage.status(s); if (s) document.getElementById("status").getAnimations().forEach(x => x.finish()); scrollTo(0, 99999); }, st);
      assert.ok(await q.evaluate(hasSt => {
        const last = [...document.querySelectorAll(".options a.option")].at(-1);
        const r = last.getBoundingClientRect();
        const limit = hasSt ? document.getElementById("status").getBoundingClientRect().top + 1 : innerHeight + 1;
        return scrollY > 0 && r.bottom <= limit && document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)?.closest("a") === last;
      }, !!st), `frame options scroll into view (${st ? "with status" : "without status"})`);
    }
    await q.evaluate(() => stage.status(""));
    await q.setViewportSize({ width: 391, height: 600 });
    // held pointer press across board entrance: link stays under the pointer from frame 0 through settling
    await q.evaluate(() => {
      stage.targets({ "!12": 3 });
      stage.wait("Listening", "");
      window.clicked = [];
      document.addEventListener("click", e => { const a = e.target.closest("a"); if (a) { e.preventDefault(); window.clicked.push(a.getAttribute("href")); } }, true);
      window.entries = []; window.holdEntries = true;
      stage.spec({ kind: "board", title: "", sections: [{ label: "Needs you", tone: "needs",
        rows: [{ ref: "!12", title: "auth fix", age: "3h", why: "CI failed" }] }] });
    });
    await q.waitForFunction(() => window.entries.length === 1);
    const linkSel = "a.wsa[href='greenlight-basement:3']";
    const ptBefore = await q.$eval(linkSel, e => { const r = e.getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2, right: r.right }; });
    await q.mouse.move(ptBefore.x, ptBefore.y);
    await q.mouse.down();
    await q.evaluate(() => { window.holdEntries = false; document.getElementById("s").getAnimations().forEach(x => x.finish()); });
    await q.waitForTimeout(250);
    const ptAfter = await q.$eval(linkSel, e => { const r = e.getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2, right: r.right }; });
    await q.mouse.up();
    assert.deepEqual(ptAfter, ptBefore, "board action link did not move during entrance");
    assert.deepEqual(await q.evaluate(() => window.clicked), ["greenlight-basement:3"], "held press across entrance clicks board action link");
    assert.deepEqual(await q.evaluate(() => window.entries), [["fade", 0, 0, "visible"]], "board entered once with zero overflow");
    // text too wide for the stage is clipped sideways only while sliding forward, and can be scrolled to once settled with zero vertical overflow
    await enters("wide card", "fade", card("wide"));
    await q.evaluate(() => stage.options(["o".repeat(150)]));
    await enters("back from wide card", "slideBack", () => q.click("#hist [data-go=back]"));
    await enters("forward to wide card clips sideways while sliding", "slideFwd", () => q.click("#hist [data-go=forward]"), "clip");
    assert.equal(await q.$eval("body", e => getComputedStyle(e).overflowX), "visible", "wide card releases sideways clip after slide-fwd");
    assert.ok(await q.evaluate(() => { const d = document.scrollingElement; scrollTo(9999, 0); return scrollX > 300 && d.scrollHeight === d.clientHeight; }), "wide text is reachable without vertical overflow");
    await q.evaluate(() => stage.text({ md: "line\n\n".repeat(80) }));
    await q.evaluate(() => document.getElementById("s").getAnimations({ subtree: true }).forEach(x => x.finish()));
    assert.ok(await q.evaluate(() => { scrollTo(0, 99999); return scrollY > 300 && document.getElementById("s").getBoundingClientRect().bottom <= innerHeight + 1; }), "a tall card scrolls to its end");
    await q.close();
  }
  // always-on (space-taking) scrollbars in Chromium: a wide card gets only a horizontal scrollbar (never a vertical one that shifts it left),
  // and a board action link stays at the same coordinates across its entrance under a held press
  if (ENGINE === "chromium") {
    const sb = await chromium.launch({ executablePath: browserPath(), ignoreDefaultArgs: ["--hide-scrollbars"] });
    try {
      const sp = await sb.newPage({ viewport: { width: 391, height: 600 } });
      await sp.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
      // force space-taking scrollbars even on macOS setups with overlay scrollbars
      await sp.addStyleTag({ content: "html::-webkit-scrollbar{width:15px;height:15px}" });
      await sp.evaluate(() => {
        for (const d of ["fast", "base"]) document.documentElement.style.setProperty("--ds-duration-" + d, "20s");
        stage.targets({ "!12": 3 });
        window.clicked = [];
        document.addEventListener("click", e => { const a = e.target.closest("a"); if (a) { e.preventDefault(); window.clicked.push(a.getAttribute("href")); } }, true);
        stage.spec({ kind: "board", title: "", sections: [{ label: "Needs you", tone: "needs",
          rows: [{ ref: "!12", title: "auth fix", age: "3h", why: "CI failed" }] }] });
      });
      await sp.waitForFunction(() => document.getElementById("s").getAnimations().length > 0);
      const linkSel = "a.wsa[href='greenlight-basement:3']";
      const r0 = await sp.$eval(linkSel, e => { const r = e.getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2, right: r.right, cw: document.documentElement.clientWidth }; });
      await sp.mouse.move(r0.x, r0.y);
      await sp.mouse.down();
      await sp.evaluate(() => document.getElementById("s").getAnimations().forEach(x => x.finish()));
      await sp.waitForTimeout(250);
      const r1 = await sp.$eval(linkSel, e => { const r = e.getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2, right: r.right, cw: document.documentElement.clientWidth }; });
      await sp.mouse.up();
      assert.equal(r0.cw, 391, "no vertical scrollbar during board entrance");
      assert.deepEqual(r1, r0, "board action link stays put with space-taking scrollbars");
      assert.deepEqual(await sp.evaluate(() => window.clicked), ["greenlight-basement:3"], "held click hits link with space-taking scrollbars");
      // wide card: horizontal bar takes height, but no vertical bar appears and the card right edge stays at 391
      await sp.evaluate(() => { stage.spec({ title: "one", kind: "list", items: [{ label: "a" }] }); document.getElementById("s").getAnimations().forEach(x => x.finish()); });
      await sp.evaluate(() => { stage.spec({ title: "wide", kind: "list", items: [{ label: "a" }] }); stage.options(["o".repeat(150)]); document.getElementById("s").getAnimations().forEach(x => x.finish()); });
      await sp.click("#hist [data-go=back]");
      await sp.evaluate(() => document.getElementById("s").getAnimations().forEach(x => x.finish()));
      await sp.click("#hist [data-go=forward]");
      await sp.waitForFunction(() => document.getElementById("s").dataset.anim === "slide-fwd");
      assert.deepEqual(await sp.evaluate(() => { const d = document.scrollingElement; return [d.clientWidth, d.clientHeight, d.scrollWidth - d.clientWidth, d.scrollHeight - d.clientHeight]; }),
        [391, 600, 0, 0], "slide-fwd to wide card spawns neither scrollbar");
      await sp.evaluate(() => document.getElementById("s").getAnimations().forEach(x => x.finish()));
      await sp.waitForFunction(() => document.getElementById("s").dataset.anim === "done");
      const settledWide = await sp.evaluate(() => { const d = document.scrollingElement;
        return { cw: d.clientWidth, ch: d.clientHeight, vOver: d.scrollHeight - d.clientHeight, hOver: d.scrollWidth - d.clientWidth, right: document.getElementById("s").getBoundingClientRect().right }; });
      assert.ok(settledWide.ch < 600 && settledWide.hOver > 300, "horizontal space-taking scrollbar appears for wide card: " + JSON.stringify(settledWide));
      assert.equal(settledWide.cw, 391, "wide card does not spawn a vertical scrollbar");
      assert.equal(settledWide.vOver, 0, "wide card has zero vertical overflow with space-taking horizontal scrollbar");
      assert.equal(settledWide.right, 391, "wide card right edge stays at 391");
    } finally {
      await sb.close();
    }
  }
  // Review-fix regressions (#1308): strict numeric coercion, all-null legend, positive-min bars, >48 sparse line dots, expanded table/timeline
  await p.evaluate(() => stage.chart({ chart: "bar", title: "Strict num", labels: ["A", "B", "C"],
    series: [{ name: "BadInputs", values: ["  ", [], [5]] }] }));
  assert.ok((await p.textContent("#s .foot")).includes("No measured observations (0 of 3)"), "whitespace/arrays stay Unknown");
  await p.evaluate(() => stage.chart({ chart: "bar", title: "All null series", labels: ["A", "B"],
    series: [{ name: "Known", values: [10, 20] }, { name: "Missing", values: [null, null] }] }));
  assert.ok((await p.textContent("#s .legend")).includes("Unknown Missing"), "all-null bar legend says Unknown, not 0");
  await p.evaluate(() => stage.chart({ chart: "bar", title: "Positive min", min: 50, max: 100, labels: ["A", "B"],
    series: [{ name: "S1", values: [60, 90] }, { name: "S2", values: [70, 80] }] }));
  const barBounds = await p.evaluate(() => {
    const svg = document.querySelector("#s svg.chart");
    const axisY = Number(svg.querySelector("line.axis:last-of-type").getAttribute("y1"));
    const rects = [...svg.querySelectorAll("rect")].map(r => ({ y: Number(r.getAttribute("y")), h: Number(r.getAttribute("height")) }));
    return { axisY, maxBottom: Math.max(...rects.map(r => r.y + r.h)), minH: Math.min(...rects.map(r => r.h)) };
  });
  assert.ok(barBounds.maxBottom <= barBounds.axisY + 1 && barBounds.minH > 0, "positive-min bars stay above axis: " + JSON.stringify(barBounds));
  await p.evaluate(() => stage.chart({ chart: "line", title: "Sparse 60",
    labels: Array.from({ length: 60 }, (_, i) => `t${i}`),
    series: [{ name: "M", values: Array.from({ length: 60 }, (_, i) => i % 2 === 0 ? 50 + (i % 10) : null) }] }));
  assert.equal(await p.locator("#s svg.chart circle").count(), 30, "all 30 isolated points in 60-point sparse line draw circles");
  await p.evaluate(() => stage.spec({ kind: "table", title: "Wide table",
    columns: ["C1", "C2", "C3", "C4", "C5", "C6", "C7"],
    rows: Array.from({ length: 15 }, (_, i) => [`r${i}`, "a", "b", "c", "d", "e", "f"]),
    tones: ["needs"] }));
  assert.equal(await p.locator("#s table.grid thead th").count(), 7, "expanded table keeps >5 columns");
  assert.equal(await p.locator("#s table.grid tbody tr").count(), 15, "expanded table keeps >10 rows");
  assert.equal(await p.locator("#s table.grid tbody tr.needs").count(), 1, "expanded table renders needs tone");

  // Round 2 review regressions (#1308): >8 series & pins preserved, timeline fmtDur rounds cleanly
  await p.evaluate(() => stage.chart({ chart: "line", title: "12 Series + 10 Pins",
    labels: Array.from({ length: 12 }, (_, i) => `t${i}`),
    series: Array.from({ length: 12 }, (_, si) => ({ name: `S${si + 1}`, values: Array.from({ length: 12 }, (_, j) => (si + 1) * 2 + j) })),
    pins: Array.from({ length: 10 }, (_, pi) => ({ index: pi, label: `P${pi + 1}` })) }));
  assert.equal(await p.locator("#s svg.chart polyline").count(), 12, "expanded chart keeps 12 series (up to 16)");
  assert.equal(await p.locator("#s svg.chart circle.pin-dot").count(), 10, "expanded chart keeps 10 pins (up to 16)");
  await p.evaluate(() => stage.spec({ kind: "timeline", title: "Durations", items: [
    { label: "Almost2h", duration_min: 119.7 },
    { label: "Almost1h", duration_min: 59.7 },
    { label: "Almost1m", duration_min: 0.995 },
    { label: "Exact2h", duration_min: 120 },
  ], observed_at: "2025-01-15T17:30:00Z" }));
  assert.deepEqual(await p.locator("#s ol.timeline li time").allTextContents(), ["2h", "1h", "1m", "2h"], "fmtDur rounds before splitting h/m/s");
  assert.match(await p.textContent("#s .foot"), /Observed Jan 1[456], \d\d:\d\d/, "timeline preserves date for historical observed_at");
  await p.evaluate(() => stage.spec({ kind: "table", title: "Historical table",
    columns: ["WS", "State"], rows: [["api", "ok"]], observed_at: "2025-01-15T17:30:00Z" }));
  assert.match(await p.textContent("#s .foot"), /Observed Jan 1[456], \d\d:\d\d/, "table preserves date for historical observed_at");
  await p.evaluate(() => stage.spec({ kind: "table", title: "Today table",
    columns: ["WS", "State"], rows: [["api", "ok"]], observed_at: new Date().toISOString() }));
  assert.match(await p.textContent("#s .foot"), /^Observed \d\d:\d\d$/, "table uses HH:mm for same-day observed_at");

  // polish regressions: Phosphor past-card WCAG AA contrast, narrow h1 + 5-col table containment, web link --ds-ring focus
  {
    const qp = await b.newPage({ viewport: { width: 440, height: 420 } });
    await qp.goto("file://" + require("path").join(__dirname, "../app/stage.html"));
    const contrast = (fg, bg) => {
      const rgb = s => s.match(/\d+/g).slice(0, 3).map(Number);
      const lum = c => {
        const [r, g, bl] = rgb(c).map(v => { const x = v / 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; });
        return 0.2126 * r + 0.7152 * g + 0.0722 * bl;
      };
      const l1 = Math.max(lum(fg), lum(bg)), l2 = Math.min(lum(fg), lum(bg));
      return (l1 + 0.05) / (l2 + 0.05);
    };
    for (const scheme of ["light", "dark"]) {
      for (const theme of [null, "phosphor"]) {
        await qp.emulateMedia({ colorScheme: scheme });
        await qp.evaluate(th => {
          document.documentElement.dataset.look = "phosphor";
          if (th) document.documentElement.dataset.theme = th;
          else delete document.documentElement.dataset.theme;
          stage.text({ lead: "Earlier turn.", md: "Waiting on CI.\n\n> secondary note" });
          stage.text({ lead: "Current turn.", md: "Done." });
        }, theme);
        await qp.click("#hist [data-go=back]");
        const past = await qp.evaluate(() => ({
          isPast: document.body.classList.contains("past"),
          leadText: document.querySelector("#s .lead")?.textContent,
          beforeContent: getComputedStyle(document.querySelector("#s"), "::before").content,
          bg: getComputedStyle(document.body).backgroundColor,
          lead: getComputedStyle(document.querySelector("#s .lead")).color,
          body: getComputedStyle(document.querySelector("#s p:not(.lead)")).color,
          dim: getComputedStyle(document.querySelector("#s p.quote")).color,
          earlier: getComputedStyle(document.querySelector("#s"), "::before").color,
        }));
        assert.ok(past.isPast, `back button sets body.past (${scheme}/${theme || "forest"})`);
        assert.equal(past.leadText, "Earlier turn.");
        assert.notEqual(past.beforeContent, "none", `Earlier ::before renders (${scheme}/${theme || "forest"})`);
        for (const role of ["lead", "body", "dim", "earlier"]) {
          const ratio = contrast(past[role], past.bg);
          assert.ok(ratio >= 4.5, `phosphor body.past ${role} (${scheme}/${theme || "forest"}): ${ratio.toFixed(2)}:1 < 4.5:1`);
        }
      }
    }
    await qp.evaluate(() => { delete document.documentElement.dataset.look; delete document.documentElement.dataset.theme; });
    const checkFit = async (sel, label) => {
      const m = await qp.evaluate(s => {
        const el = document.querySelector(s);
        return {
          found: !!el,
          elScroll: el ? el.scrollWidth : -1,
          elClient: el ? el.clientWidth : -1,
          docScroll: document.documentElement.scrollWidth,
          vw: window.innerWidth,
        };
      }, sel);
      assert.ok(m.found && m.elScroll <= m.elClient + 1 && m.docScroll <= m.vw + 1, `${label} (${sel}): ${JSON.stringify(m)}`);
    };
    for (const width of [320, 440]) {
      await qp.setViewportSize({ width, height: 420 });
      await qp.evaluate(() => stage.spec({
        kind: "diff",
        eyebrow: "org/authentication/middleware/very_long_unbroken_eyebrow_identifier",
        title: "src/authentication/middleware/session_validator.py",
        files: [{ path: "src/authentication/middleware/session_validator.py", add: 12, del: 4 }],
      }));
      await checkFit(".eyebrow", `diff eyebrow fits at ${width}px`);
      await checkFit("h1", `diff h1 fits at ${width}px`);
      await qp.evaluate(() => stage.wait(
        "src/authentication/middleware/session_validator.py",
        "checking_very_long_unbroken_subtitle_authentication_session_validator_path",
      ));
      await checkFit(".sub", `wait sub fits at ${width}px`);
      await qp.evaluate(() => stage.spec({
        kind: "lifecycle",
        eyebrow: "org/authentication/middleware/very_long_unbroken_eyebrow_identifier",
        title: "src/authentication/middleware/session_validator.py",
        at: "3.2",
        holder: "very_long_unbroken_footer_agent_session_validator_identifier_token",
        stages: [{ label: "mr_open", state: "done" }, { label: "ci_green", state: "now" }],
      }));
      await checkFit(".foot", `lifecycle foot fits at ${width}px`);
    }
    await qp.setViewportSize({ width: 320, height: 420 });
    for (const run of [
      () => qp.evaluate(() => stage.spec({
        kind: "table",
        title: "Board status",
        columns: ["Workspace", "MR", "CI", "Review", "Action"],
        rows: [
          ["auth_session_validator", "!4834", "passed", "approved", "merge"],
          ["billing_webhook_retry", "!5013", "failed", "pending", "rerun"],
        ],
        tones: ["ok", "bad"],
      })),
      () => qp.evaluate(() => stage.text({
        lead: "Table",
        md: "| Workspace | MR | CI | Review | Action |\n|---|---|---|---|---|\n| auth_session_validator | !4834 | passed | approved | merge |",
      })),
    ]) {
      await run();
      const tm = await qp.evaluate(() => ({
        docScroll: document.documentElement.scrollWidth,
        bodyScroll: document.body.scrollWidth,
        vw: window.innerWidth,
      }));
      assert.ok(tm.docScroll <= tm.vw + 1 && tm.bodyScroll <= tm.vw + 1, `5-col table.grid does not overflow 320px page: ${JSON.stringify(tm)}`);
    }
    // overflowing 5-col tables: page stays contained and real horizontal wheel input reveals the rightmost column
    for (const [label, renderWide] of [
      ["spec table", () => qp.evaluate(() => stage.spec({
        kind: "table",
        title: "Wide board",
        columns: ["Workspace", "BranchRefIdentifier", "PipelineJobIdentifier", "ReviewerHandleName", "FinalActionToken"],
        rows: [
          ["auth_session_validator", "feat_auth_session_token_ref", "pipeline_stage_webkit_ui_check", "reviewer_cross_model_check", "READY_TO_MERGE_FINAL"],
        ],
        tones: ["ok"],
      }))],
      ["markdown pipe table", () => qp.evaluate(() => stage.text({
        lead: "Wide table",
        md: "| Workspace | BranchRefIdentifier | PipelineJobIdentifier | ReviewerHandleName | FinalActionToken |\n|---|---|---|---|---|\n| auth_session_validator | feat_auth_session_token_ref | pipeline_stage_webkit_ui_check | reviewer_cross_model_check | READY_TO_MERGE_FINAL |",
      }))],
    ]) {
      await renderWide();
      const before = await qp.evaluate(() => {
        const wrap = document.querySelector(".table-wrap");
        const last = wrap?.querySelector("tbody tr td:last-child");
        const wr = wrap?.getBoundingClientRect(), lr = last?.getBoundingClientRect();
        return {
          docScroll: document.documentElement.scrollWidth,
          bodyScroll: document.body.scrollWidth,
          vw: window.innerWidth,
          wrapScroll: wrap?.scrollWidth || 0,
          wrapClient: wrap?.clientWidth || 0,
          scrollLeft: wrap?.scrollLeft || 0,
          wrapBox: wr ? { x: wr.x, y: wr.y, width: wr.width, height: wr.height, right: wr.right } : null,
          lastRight: lr ? lr.right : -1,
        };
      });
      assert.ok(before.docScroll <= before.vw + 1 && before.bodyScroll <= before.vw + 1, `${label}: page does not overflow 320px: ${JSON.stringify(before)}`);
      assert.ok(before.wrapScroll > before.wrapClient + 20, `${label}: .table-wrap actually overflows horizontally: ${JSON.stringify(before)}`);
      assert.ok(before.lastRight > before.wrapBox.right + 1, `${label}: final cell starts off-screen right: ${JSON.stringify(before)}`);
      await qp.mouse.move(before.wrapBox.x + before.wrapBox.width / 2, before.wrapBox.y + before.wrapBox.height / 2);
      const maxScroll = before.wrapScroll - before.wrapClient;
      for (let i = 0; i < 6; i++) {
        await qp.mouse.wheel(Math.ceil(maxScroll / 2), 0);
        const cur = await qp.evaluate(() => document.querySelector(".table-wrap").scrollLeft);
        if (cur >= maxScroll - 2) break;
      }
      await qp.waitForFunction(() => document.querySelector(".table-wrap").scrollLeft > 0);
      await qp.evaluate(() => new Promise(resolve => {
        const w = document.querySelector(".table-wrap");
        let last = w.scrollLeft, stable = 0;
        const step = () => {
          if (w.scrollLeft === last) { stable++; if (stable >= 4) return setTimeout(resolve, 110); }
          else { last = w.scrollLeft; stable = 0; }
          requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
      }));
      const after = await qp.evaluate(() => {
        const wrap = document.querySelector(".table-wrap");
        const last = wrap.querySelector("tbody tr td:last-child");
        const wr = wrap.getBoundingClientRect(), lr = last.getBoundingClientRect();
        return { scrollLeft: wrap.scrollLeft, lastLeft: lr.left, lastRight: lr.right, wrapLeft: wr.left, wrapRight: wr.right };
      });
      assert.ok(after.scrollLeft > 0, `${label}: wheel scrolled .table-wrap: ${JSON.stringify(after)}`);
      assert.ok(after.lastLeft >= after.wrapLeft - 1 && after.lastRight <= after.wrapRight + 1, `${label}: final cell became visible inside .table-wrap: ${JSON.stringify(after)}`);
    }
    await qp.evaluate(() => { window.__rz = new Promise(r => addEventListener("resize", () => setTimeout(r, 65), { once: true })); });
    await qp.setViewportSize({ width: 440, height: 240 });
    await qp.evaluate(() => window.__rz);
    await qp.evaluate(() => {
      stage.text({ lead: "Read the docs", md: "Check [GitLab CI docs](https://docs.gitlab.com)." });
      document.activeElement?.blur();
    });
    await qp.click("#s .lead");
    const tab = ENGINE === "webkit" ? "Alt+Tab" : "Tab";
    await qp.keyboard.press(tab);
    const linkFocus = await qp.evaluate(() => {
      const a = document.activeElement, cs = getComputedStyle(a);
      const probe = document.createElement("span");
      probe.style.boxShadow = "var(--ds-ring)";
      document.body.append(probe);
      const ring = getComputedStyle(probe).boxShadow;
      probe.remove();
      return { href: a?.getAttribute("href"), outlineStyle: cs.outlineStyle, boxShadow: cs.boxShadow, ring };
    });
    assert.equal(linkFocus.href, "https://docs.gitlab.com/");
    assert.equal(linkFocus.outlineStyle, "none", "web link suppresses browser default focus outline");
    assert.equal(linkFocus.boxShadow, linkFocus.ring, "web link applies --ds-ring on :focus-visible");
    await qp.close();
  }
  { // Out-of-range chart bounds, chart provenance in Canvas, and flow metadata footer at 480x620
    const bp = await b.newPage({ viewport: { width: 480, height: 620 } });
    bp.on("pageerror", e => { throw e; });
    await bp.goto("file://" + require("path").join(__dirname, "../app/stage.html"), { waitUntil: "load" });
    await bp.evaluate(() => {
      stage.chart({
        chart: "line",
        title: "CI minutes",
        unit: "min",
        min: 20,
        max: 60,
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "CI", values: [10, 50, 120] }],
        source: "CI-Runner",
        observed_at: "2027-01-01T00:00:00Z",
        note: "Spike Wednesday",
      });
    });
    const measureLineBounds = () => bp.evaluate(() => {
      const h1 = document.querySelector("#s h1").getBoundingClientRect();
      const svg = document.querySelector("svg.chart");
      const svgR = svg.getBoundingClientRect();
      const circles = [...svg.querySelectorAll("circle")].map(c => {
        const r = c.getBoundingClientRect();
        return { cy: Number(c.getAttribute("cy")), top: r.top, bottom: r.bottom };
      });
      const texts = [...svg.querySelectorAll("text")].map(t => {
        const r = t.getBoundingClientRect();
        return { text: t.textContent, top: r.top, bottom: r.bottom };
      });
      const foot = document.querySelector("#s .foot")?.textContent || "";
      return { h1Bottom: h1.bottom, svgTop: svgR.top, svgBottom: svgR.bottom, circles, texts, foot };
    });
    const b1 = await measureLineBounds();
    assert.equal(b1.circles.length, 3, "line chart plots all three points");
    for (const c of b1.circles) {
      assert.ok(c.cy >= 0, `line circle cy stays inside viewBox: ${JSON.stringify(b1)}`);
      assert.ok(c.top >= b1.h1Bottom - 1 && c.top >= b1.svgTop - 1 && c.bottom <= b1.svgBottom + 1,
        `line circle stays below title and inside SVG: ${JSON.stringify(b1)}`);
    }
    for (const t of b1.texts) {
      assert.ok(t.top >= b1.h1Bottom - 1, `chart label stays below title: ${JSON.stringify(t)} vs h1=${b1.h1Bottom}`);
    }
    assert.ok(b1.foot.includes("CI-Runner") && b1.foot.includes("Observed ") && b1.foot.includes("Spike Wednesday"),
      `line chart footer preserves source, observed_at, and note: ${b1.foot}`);

    // Bar chart with provenance + note, then go Back to verify line chart bounds survive history navigation
    await bp.evaluate(() => {
      stage.chart({
        chart: "bar",
        title: "CI duration",
        unit: "min",
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "CI", values: [12, 18, 9] }],
        source: "Runner",
        observed_at: "2027-01-01T00:00:00Z",
        note: "Median run time",
      });
    });
    const barFoot = await bp.evaluate(() => document.querySelector("#s .foot")?.textContent || "");
    assert.ok(barFoot.includes("Runner") && barFoot.includes("Observed ") && barFoot.includes("Median run time") && barFoot.includes("avg "),
      `bar chart footer preserves mean, note, source, and observed_at: ${barFoot}`);

    await bp.click("#hist [data-go=back]");
    const bBack = await measureLineBounds();
    assert.equal(bBack.circles.length, 3, "line chart keeps all three points after Back");
    for (const c of bBack.circles) {
      assert.ok(c.cy >= 0 && c.top >= bBack.h1Bottom - 1, `line circle stays inside plot after Back: ${JSON.stringify(bBack)}`);
    }

    // Two-node flow with provenance and note keeps 2 items and shows metadata in footer
    await bp.evaluate(() => {
      stage.spec({
        kind: "flow",
        title: "Merge chain",
        source: "Runner",
        observed_at: "2027-01-01T00:00:00Z",
        note: "Deployment pending",
        items: [{ label: "Check", detail: "" }, { label: "Merge", detail: "" }],
      });
    });
    const flowInfo = await bp.evaluate(() => ({
      items: [...document.querySelectorAll("#s .items.flow li b")].map(e => e.textContent),
      foot: document.querySelector("#s .foot")?.textContent || "",
    }));
    assert.deepEqual(flowInfo.items, ["Check", "Merge"], "flow renders only the two real steps");
    assert.ok(flowInfo.foot.includes("Runner") && flowInfo.foot.includes("Observed ") && flowInfo.foot.includes("Deployment pending"),
      `flow footer shows provenance and note: ${flowInfo.foot}`);

    // Out-of-range upper and lower limits also widen bounds so limit lines stay inside the SVG plot
    for (const [label, spec] of [
      ["upper limit", { chart: "line", title: "Upper limit", min: 0, max: 60, limit: 150, labels: ["A", "B"], series: [{ name: "S", values: [20, 40] }] }],
      ["lower limit", { chart: "line", title: "Lower limit", min: 20, max: 60, limit: -10, labels: ["A", "B"], series: [{ name: "S", values: [30, 50] }] }],
    ]) {
      await bp.evaluate(s => stage.chart(s), spec);
      const limBox = await bp.evaluate(() => {
        const svg = document.querySelector("svg.chart").getBoundingClientRect();
        const lim = document.querySelector("svg.chart line.limit").getBoundingClientRect();
        return { svgTop: svg.top, svgBottom: svg.bottom, limTop: lim.top, limBottom: lim.bottom };
      });
      assert.ok(limBox.limTop >= limBox.svgTop - 1 && limBox.limBottom <= limBox.svgBottom + 1,
        `${label} stays inside SVG plot: ${JSON.stringify(limBox)}`);
    }

    // Negative limit on a positive stacked bar chart must not disable stacking
    await bp.evaluate(() => {
      stage.chart({
        chart: "bar",
        title: "Stacked with negative limit",
        stacked: true,
        limit: -10,
        labels: ["Mon", "Tue"],
        series: [{ name: "A", values: [10, 20] }, { name: "B", values: [5, 15] }],
      });
    });
    const stackedRects = await bp.evaluate(() => [...document.querySelectorAll("svg.chart rect")].map(r => ({
      x: Number(r.getAttribute("x")),
      y: Number(r.getAttribute("y")),
      h: Number(r.getAttribute("height")),
    })));
    assert.equal(stackedRects.length, 4, "stacked bar draws all four segments");
    assert.ok(Math.abs(stackedRects[0].x - stackedRects[1].x) < 0.5 && Math.abs(stackedRects[2].x - stackedRects[3].x) < 0.5,
      `negative limit keeps bar series stacked on shared x columns: ${JSON.stringify(stackedRects)}`);

    // Positive limit on a multi-series bar chart still scales the upper bound to include the limit
    await bp.evaluate(() => {
      stage.chart({
        chart: "bar",
        title: "Bar with positive limit",
        limit: 100,
        labels: ["Mon", "Tue"],
        series: [{ name: "A", values: [10, 20] }, { name: "B", values: [15, 25] }],
      });
    });
    const barLim = await bp.evaluate(() => {
      const svg = document.querySelector("svg.chart");
      const maxH = Math.max(...[...svg.querySelectorAll("rect")].map(r => Number(r.getAttribute("height"))));
      const vbH = Number(svg.getAttribute("viewBox").split(" ")[3]);
      const plotH = vbH - 26 - 28;
      return { maxH, plotH, ratio: maxH / plotH };
    });
    assert.ok(barLim.ratio > 0.2 && barLim.ratio < 0.35, `positive bar limit scales upper bound to 100 (25/100 ratio): ${JSON.stringify(barLim)}`);

    // Incomplete or truncated timelines qualify measured subtotal and coverage (and keep it across Back navigation)
    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Merge",
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Review", duration_min: null },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 29m (2 of 3 phases)");
    await bp.evaluate(() => stage.spec({ kind: "list", title: "Later reply", items: ["ok"] }));
    await bp.locator('#hist button[data-go="back"]').click();
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 29m (2 of 3 phases)",
      "Back navigation preserves qualified subtotal on missing-duration timeline");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Merge zero",
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Review", duration_min: 0 },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, total 29m",
      "measured 0m counts as complete total, distinct from null");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Merge complete",
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Review", duration_min: 47 },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, total 1h 16m");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "34 steps",
        items: Array.from({ length: 34 }, (_, i) => ({ label: `Step ${i + 1}`, duration_min: 2 })),
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 1h 4m (32 of 34 phases)",
      "truncated 34-phase timeline announces 32-phase measured subtotal, not full total");
    await bp.evaluate(() => stage.spec({ kind: "list", title: "Another reply", items: ["done"] }));
    await bp.locator('#hist button[data-go="back"]').click();
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 1h 4m (32 of 34 phases)",
      "Back navigation preserves qualified subtotal on truncated timeline");
    assert.match(await bp.textContent(".foot"), /Showing 32 of 34 items/);

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Partial timeline",
        partial: true,
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 29m (partial data)");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Partial missing timeline",
        partial: true,
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Review", duration_min: null },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 29m (2 of 3 phases, partial data)");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Explicit truncated timeline",
        truncated: true,
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 29m (partial data)",
      "explicit truncated=true below 32 items qualifies subtotal");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Partial note only timeline",
        partial_note: "Latest two phases only",
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 29m (partial data)",
      "nonblank partial_note without partial=true qualifies subtotal");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Whitespace partial note timeline",
        partial_note: "   \n ",
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, total 29m",
      "whitespace-only partial_note preserves complete total");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Truncated note only timeline",
        truncated_note: "Earlier phases omitted",
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Review", duration_min: 47 },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 1h 16m (partial data)",
      "nonblank truncated_note without truncated=true qualifies subtotal");
    assert.match(await bp.textContent(".foot"), /Earlier phases omitted/);
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After truncated note", items: ["ok"] }));
    await bp.locator('#hist button[data-go="back"]').click();
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 1h 16m (partial data)",
      "Back navigation preserves qualified subtotal on truncated_note timeline");
    assert.match(await bp.textContent(".foot"), /Earlier phases omitted/);

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Truncated note missing timeline",
        truncated_note: "Earlier phases omitted",
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Review", duration_min: null },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, measured subtotal 29m (2 of 3 phases, partial data)",
      "nonblank truncated_note combines with missing phase duration");

    await bp.evaluate(() => {
      stage.spec({
        kind: "timeline",
        title: "Whitespace truncated note timeline",
        truncated_note: "   \n ",
        items: [
          { label: "Build", duration_min: 18 },
          { label: "Review", duration_min: 47 },
          { label: "Merge", duration_min: 11 },
        ],
      });
    });
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, total 1h 16m",
      "whitespace-only truncated_note preserves complete total");
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After whitespace truncated note", items: ["ok"] }));
    await bp.locator('#hist button[data-go="back"]').click();
    assert.equal(await bp.getAttribute(".phases", "aria-label"), "Phase durations, total 1h 16m",
      "Back navigation preserves complete total on whitespace-only truncated_note timeline");

    // Direct stage.chart separates upstream truncation from local display caps (including across Back)
    await bp.evaluate(() => {
      stage.chart({
        chart: "line",
        title: "Upstream truncated CI",
        unit: "min",
        truncated: true,
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "Build", values: [10, 12, 15] }],
      });
    });
    const upTruncDirect = await bp.textContent(".foot") || "";
    assert.ok(upTruncDirect.includes("truncated data") && !upTruncDirect.includes("showing 3 of 3"),
      `upstream truncated chart must warn instead of showing 3 of 3: ${upTruncDirect}`);
    await bp.evaluate(() => stage.spec({ kind: "list", title: "Next card", items: [{ label: "step" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const upTruncBack = await bp.textContent(".foot") || "";
    assert.ok(upTruncBack.includes("truncated data") && !upTruncBack.includes("showing 3 of 3"),
      `Back navigation preserves upstream truncation warning without showing 3 of 3: ${upTruncBack}`);

    await bp.evaluate(() => {
      const labels = Array.from({ length: 289 }, (_, i) => `P${i + 1}`);
      const values = Array.from({ length: 289 }, (_, i) => (i % 10) + 1);
      stage.chart({
        chart: "line",
        title: "Locally capped series",
        unit: "min",
        labels,
        series: [{ name: "Build", values }],
      });
    });
    const capOnlyFoot = await bp.textContent(".foot") || "";
    assert.ok(capOnlyFoot.includes("showing 288 of 289") && !capOnlyFoot.includes("truncated data"),
      `local cap reports showing 288 of 289: ${capOnlyFoot}`);

    await bp.evaluate(() => {
      const labels = Array.from({ length: 289 }, (_, i) => `P${i + 1}`);
      const values = Array.from({ length: 289 }, (_, i) => (i % 10) + 1);
      stage.chart({
        chart: "line",
        title: "Upstream truncated and locally capped",
        unit: "min",
        truncated: true,
        labels,
        series: [{ name: "Build", values }],
      });
    });
    const bothTruncFoot = await bp.textContent(".foot") || "";
    assert.ok(bothTruncFoot.includes("truncated data") && bothTruncFoot.includes("showing 288 of 289"),
      `upstream truncated + local cap reports both: ${bothTruncFoot}`);

    await bp.evaluate(() => {
      stage.chart({
        chart: "line",
        title: "Partial note plus upstream truncation",
        unit: "min",
        partial_note: "Estimated values",
        truncated: true,
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "Build", values: [10, 12, 15] }],
      });
    });
    const partialPlusTrunc = await bp.textContent(".foot") || "";
    assert.ok(partialPlusTrunc.includes("Estimated values") && partialPlusTrunc.includes("truncated data") && !partialPlusTrunc.includes("showing 3 of 3"),
      `partial_note must not suppress upstream truncation warning: ${partialPlusTrunc}`);

    await bp.evaluate(() => {
      stage.chart({
        chart: "line",
        title: "Both notes",
        unit: "min",
        partial_note: "Runner outage",
        truncated_note: "Earlier days omitted",
        truncated: true,
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "Build", values: [10, 12, 15] }],
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "Other card", items: [{ label: "x" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const bothNotesBack = await bp.textContent(".foot") || "";
    assert.ok(bothNotesBack.includes("Runner outage") && bothNotesBack.includes("Earlier days omitted") && !bothNotesBack.includes("showing 3 of 3"),
      `both partial_note and truncated_note survive Back navigation: ${bothNotesBack}`);

    await bp.evaluate(() => {
      stage.chart({
        chart: "line",
        title: "Identical notes",
        unit: "min",
        partial_note: "Runner outage",
        truncated_note: " Runner outage ",
        truncated: true,
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "Build", values: [10, 12, 15] }],
      });
    });
    const dupNotesFoot = await bp.textContent(".foot") || "";
    assert.ok(dupNotesFoot.includes("Runner outage") && dupNotesFoot.includes("truncated data") && !dupNotesFoot.includes("showing 3 of 3"),
      `identical partial_note and truncated_note still keep truncated data warning: ${dupNotesFoot}`);

    await bp.evaluate(() => {
      stage.chart({
        chart: "line",
        title: "Duplicate truncated data note",
        unit: "min",
        partial_note: "truncated data",
        truncated_note: "truncated data",
        truncated: true,
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "Build", values: [10, 12, 15] }],
      });
    });
    const dupTruncDataFoot = await bp.textContent(".foot") || "";
    assert.equal(dupTruncDataFoot.split("truncated data").length - 1, 1,
      `identical 'truncated data' notes must not duplicate warning: ${dupTruncDataFoot}`);

    await bp.evaluate(() => {
      stage.chart({
        chart: "line",
        title: "Complete CI",
        unit: "min",
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "Build", values: [10, 12, 15] }],
      });
    });
    const completeLineFoot = await bp.textContent(".foot") || "";
    assert.ok(!completeLineFoot.includes("truncated") && !completeLineFoot.includes("partial") && !completeLineFoot.includes("showing "),
      `complete chart emits no truncation warning: ${completeLineFoot}`);

    await bp.evaluate(() => {
      stage.chart({
        chart: "bar",
        title: "Complete stacked",
        stacked: true,
        unit: "min",
        labels: ["Mon", "Tue", "Wed"],
        series: [
          { name: "Build", values: [10, 5, 0] },
          { name: "Review", values: [2, 4, 0] },
        ],
      });
    });
    const completeStackFoot = await bp.textContent(".foot") || "";
    assert.ok(completeStackFoot.includes("Build: total 15 min · avg 5 min") && completeStackFoot.includes("Review: total 6 min · avg 2 min")
      && !completeStackFoot.includes("measured subtotal"),
      `complete stacked bar keeps unqualified total: ${completeStackFoot}`);

    // Lifecycle >12 stages keeps the 13th blocking stage, partial warning and provenance across Back navigation
    await bp.evaluate(() => {
      const stages = Array.from({ length: 12 }, (_, i) => ({ label: `Check ${i + 1}`, state: "done", detail: "passed" }));
      stages.push({ label: "Blocked", state: "now", detail: "pending approval", tone: "needs" });
      stage.spec({
        kind: "lifecycle",
        title: "Release pipeline",
        stages,
        partial: true,
        partial_note: "Latest checks only",
        source: "gitlab-ci",
        observed_at: "2027-01-01T10:15:00Z",
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "Other card", items: [{ label: "x" }] }));
    await bp.locator("#hist [data-go=back]").click();
    assert.equal(await bp.locator("ol.life li").count(), 13, "lifecycle keeps 13th blocking stage");
    assert.ok((await bp.textContent("ol.life li.now") || "").includes("Blocked") && (await bp.textContent("ol.life li.now") || "").includes("pending approval"),
      "13th blocking stage survives Back navigation");
    const lifeFoot = await bp.textContent(".foot") || "";
    assert.ok(lifeFoot.includes("Latest checks only") && lifeFoot.includes("gitlab-ci") && lifeFoot.includes("Observed "),
      `lifecycle preserves partial warning and provenance: ${lifeFoot}`);

    // Lifecycle past the 64-stage cap labels the omission count
    await bp.evaluate(() => {
      const stages = Array.from({ length: 70 }, (_, i) => ({ label: `Stage ${i + 1}`, state: i < 69 ? "done" : "now" }));
      stage.spec({ kind: "lifecycle", title: "Huge lifecycle", stages });
    });
    assert.equal(await bp.locator("ol.life li").count(), 64);
    assert.ok((await bp.textContent(".foot") || "").includes("Showing 64 of 70 stages"), "lifecycle labels omission past cap");

    // metaFoot preserves distinct and identical partial_note / truncated_note with truncated: true
    await bp.evaluate(() => {
      stage.spec({
        kind: "lifecycle",
        title: "Dup notes lifecycle",
        stages: [{ label: "Check 1", state: "done" }],
        partial_note: "Runner outage",
        truncated_note: "Runner outage",
        truncated: true,
        source: "gitlab-ci",
      });
    });
    const dupLifeFoot = await bp.textContent(".foot") || "";
    assert.ok(dupLifeFoot.includes("Runner outage") && dupLifeFoot.includes("truncated data") && dupLifeFoot.includes("gitlab-ci"),
      `identical partial_note and truncated_note keep truncated warning: ${dupLifeFoot}`);

    // Diff past file/line caps labels omission counts and preserves provenance
    await bp.evaluate(() => {
      const files = Array.from({ length: 11 }, (_, i) => ({ path: `f${i + 1}.swift`, add: 2, del: 1 }));
      const lines = Array.from({ length: 41 }, (_, i) => ({ t: "+", s: `line ${i + 1}` }));
      stage.spec({ kind: "diff", title: "Large diff", files, lines, source: "git", truncated_note: "Earlier hunks omitted" });
    });
    const diffFoot = await bp.textContent(".foot") || "";
    assert.ok(diffFoot.includes("Showing 10 of 11 files") && diffFoot.includes("showing 40 of 41 lines")
      && diffFoot.includes("git") && diffFoot.includes("Earlier hunks omitted"),
      `diff labels file/line omissions and provenance: ${diffFoot}`);

    // Generic card (list) past the 64-item cap labels omission count and preserves provenance
    await bp.evaluate(() => {
      const items = Array.from({ length: 65 }, (_, i) => ({ label: `Item ${i + 1}` }));
      stage.spec({ kind: "list", title: "Long list", items, source: "greenlight" });
    });
    assert.equal(await bp.locator("ul.items li").count(), 64);
    const listFoot = await bp.textContent(".foot") || "";
    assert.ok(listFoot.includes("Showing 64 of 65 items") && listFoot.includes("greenlight"),
      `generic card labels omission past cap: ${listFoot}`);

    // Four-backtick fenced code containing a triple-backtick shell fence and literal Markdown stays one exact <pre>
    const nestedMd = "```sh\necho hi\n```\n# Literal heading\n- literal bullet";
    await bp.evaluate(src => {
      stage.text({ lead: "", md: "````markdown\n" + src + "\n````" });
    }, nestedMd);
    assert.equal(await bp.locator("#s pre").count(), 1, "nested fenced code renders as one pre block");
    assert.equal(await bp.locator("#s h1, #s h2, #s ul, #s li").count(), 0, "literal markdown inside nested fence must not become prose");
    assert.equal(await bp.textContent("#s pre"), nestedMd, "nested fenced code preserves bytes exactly");

    // 289-point CI line ending [9, null]: keeps the latest 288 points (Run 2..Run 289), shifts pins, and announces Run 289 Unknown (not stale Run 288) across Back
    await bp.evaluate(() => {
      const labels = Array.from({ length: 289 }, (_, i) => `Run ${i + 1}`);
      const values = Array.from({ length: 287 }, () => 4).concat([9, null]);
      stage.chart({
        chart: "line",
        title: "CI",
        unit: "min",
        labels,
        series: [{ name: "CI", values }],
        pins: [
          { index: 0, label: "Dropped early pin" },
          { index: 287, label: "Spike on Run 288", at: "Run 288" },
        ],
      });
    });
    const cap289Aria = await bp.getAttribute("svg.chart", "aria-label") || "";
    const cap289Foot = await bp.textContent(".foot") || "";
    assert.ok(!cap289Aria.includes("latest Run 288 9 min"), `289-point line must not announce stale Run 288 as latest: ${cap289Aria}`);
    assert.ok(cap289Aria.includes("latest Run 289 Unknown (last measured CI Run 288 9 min)"), `289-point line announces true latest Run 289 Unknown: ${cap289Aria}`);
    assert.ok(cap289Foot.includes("showing 288 of 289"), `289-point line reports cap in footer: ${cap289Foot}`);
    assert.equal(await bp.locator("ol.pins li").count(), 1, "only in-window pin survives tail cap");
    assert.ok((await bp.textContent("ol.pins li") || "").includes("Spike on Run 288"), "shifted pin keeps Run 288 label");
    await bp.evaluate(() => stage.spec({ kind: "list", title: "Other card", items: [{ label: "x" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const cap289BackAria = await bp.getAttribute("svg.chart", "aria-label") || "";
    const cap289BackFoot = await bp.textContent(".foot") || "";
    assert.ok(cap289BackAria.includes("latest Run 289 Unknown (last measured CI Run 288 9 min)") && !cap289BackAria.includes("latest Run 288 9 min"),
      `Back navigation preserves true latest Run 289 Unknown: ${cap289BackAria}`);
    assert.ok(cap289BackFoot.includes("showing 288 of 289"), `Back navigation preserves showing 288 of 289: ${cap289BackFoot}`);

    // Inline-expanded 289-point payload (already tail-sliced to Run 2..Run 289 with partial_note) announces Run 289 Unknown across Back
    await bp.evaluate(() => {
      const labels = Array.from({ length: 288 }, (_, i) => `Run ${i + 2}`);
      const values = Array.from({ length: 286 }, () => 4).concat([9, null]);
      stage.chart({
        chart: "line",
        title: "CI",
        unit: "min",
        partial: true,
        partial_note: "Showing 288 of 289 points",
        labels,
        series: [{ name: "CI", values }],
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "Next card", items: [{ label: "y" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const exp289Aria = await bp.getAttribute("svg.chart", "aria-label") || "";
    const exp289Foot = await bp.textContent(".foot") || "";
    assert.ok(exp289Aria.includes("latest Run 289 Unknown (last measured CI Run 288 9 min)") && exp289Foot.includes("Showing 288 of 289 points"),
      `inline-expanded 289-point payload preserves Run 289 Unknown across Back: ${exp289Aria} | ${exp289Foot}`);

    // Upstream truncated line chart qualifies final point as "last displayed" instead of unqualified "latest" across Back
    await bp.evaluate(() => {
      stage.chart({
        chart: "line",
        title: "Upstream truncated",
        unit: "min",
        truncated: true,
        labels: ["Mon", "Tue", "Wed"],
        series: [{ name: "Build", values: [10, 12, 15] }],
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After trunc", items: [{ label: "z" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const truncAria = await bp.getAttribute("svg.chart", "aria-label") || "";
    const truncFoot = await bp.textContent(".foot") || "";
    assert.ok(truncAria.includes("Build last displayed Wed 15 min") && !truncAria.includes("Build latest Wed"),
      `upstream truncated line qualifies last displayed point across Back: ${truncAria}`);
    assert.ok(truncFoot.includes("displayed avg 12.3 min") && !/(^|· )avg 12\.3 min/.test(truncFoot),
      `upstream truncated line qualifies displayed avg across Back: ${truncFoot}`);

    // Capped 41-point bar chart with omitted 100 min outlier qualifies displayed subtotal/avg across Back (never "total 40 min")
    await bp.evaluate(() => {
      const labels = Array.from({ length: 41 }, (_, i) => `Run ${i + 1}`);
      const values = Array.from({ length: 40 }, () => 1).concat([100]);
      stage.chart({
        chart: "bar",
        title: "CI",
        unit: "min",
        labels,
        series: [{ name: "CI", values }],
      });
    });
    const cap41Direct = await bp.textContent(".foot") || "";
    assert.ok(cap41Direct.includes("displayed subtotal 40 min · displayed avg 1 min") && cap41Direct.includes("showing 40 of 41")
      && !/\btotal 40 min/.test(cap41Direct) && !/(^|· )avg 1 min/.test(cap41Direct),
      `capped 41-point bar qualifies displayed subtotal and avg: ${cap41Direct}`);
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After cap41", items: [{ label: "next" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const cap41Back = await bp.textContent(".foot") || "";
    assert.ok(cap41Back.includes("displayed subtotal 40 min · displayed avg 1 min") && cap41Back.includes("showing 40 of 41")
      && !/\btotal 40 min/.test(cap41Back) && !/(^|· )avg 1 min/.test(cap41Back),
      `capped 41-point bar preserves displayed subtotal and avg across Back: ${cap41Back}`);

    // Swift-shaped 40-point bar chart with partial=true and partial_note qualifies displayed subtotal/avg across Back
    await bp.evaluate(() => {
      const labels = Array.from({ length: 40 }, (_, i) => `Run ${i + 1}`);
      const values = Array.from({ length: 40 }, () => 1);
      stage.chart({
        chart: "bar",
        title: "CI",
        unit: "min",
        partial: true,
        partial_note: "Showing 40 of 41 points",
        labels,
        series: [{ name: "CI", values }],
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After partial40", items: [{ label: "next" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const partial40Back = await bp.textContent(".foot") || "";
    assert.ok(partial40Back.includes("displayed subtotal 40 min · displayed avg 1 min") && partial40Back.includes("Showing 40 of 41 points")
      && !/\btotal 40 min/.test(partial40Back) && !/(^|· )avg 1 min/.test(partial40Back),
      `Swift-shaped partial 40-point bar qualifies displayed subtotal and avg across Back: ${partial40Back}`);

    // Complete 40-point bar control keeps unqualified total and avg across Back
    await bp.evaluate(() => {
      const labels = Array.from({ length: 40 }, (_, i) => `Run ${i + 1}`);
      const values = Array.from({ length: 40 }, () => 1);
      stage.chart({
        chart: "bar",
        title: "CI complete 40",
        unit: "min",
        labels,
        series: [{ name: "CI", values }],
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After complete40", items: [{ label: "next" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const complete40Back = await bp.textContent(".foot") || "";
    assert.ok(complete40Back.includes("total 40 min · avg 1 min") && !complete40Back.includes("displayed subtotal") && !complete40Back.includes("displayed avg"),
      `complete 40-point bar keeps unqualified total and avg across Back: ${complete40Back}`);

    // Ledger bar (<=16 bars) marked partial/truncated/note qualifies displayed subtotal, avg, peak across Back; whitespace-only notes stay complete
    await bp.evaluate(() => {
      stage.chart({
        chart: "bar",
        title: "Ledger truncated",
        unit: "min",
        truncated_note: "Earlier runs omitted",
        labels: ["Run 1", "Run 2", "Run 3"],
        series: [{ name: "CI", values: [2, 4, 6] }],
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After ledger trunc", items: [{ label: "next" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const ledgerTruncBack = await bp.textContent(".foot") || "";
    assert.ok(ledgerTruncBack.includes("displayed subtotal 12 min · displayed avg 4 min · displayed peak Run 3")
      && ledgerTruncBack.includes("Earlier runs omitted") && !/\btotal 12 min/.test(ledgerTruncBack),
      `ledger bar with truncated_note qualifies displayed subtotal, avg and peak across Back: ${ledgerTruncBack}`);

    await bp.evaluate(() => {
      stage.chart({
        chart: "bar",
        title: "Ledger partial missing",
        unit: "min",
        partial: true,
        labels: ["Run 1", "Run 2", "Run 3"],
        series: [{ name: "CI", values: [2, null, 6] }],
      });
    });
    const ledgerPartialMiss = await bp.textContent(".foot") || "";
    assert.ok(ledgerPartialMiss.includes("displayed subtotal 8 min · displayed avg 4 min (2 of 3 displayed) · displayed peak Run 3")
      && !/\btotal 8 min/.test(ledgerPartialMiss),
      `ledger bar with partial=true and missing value qualifies displayed coverage: ${ledgerPartialMiss}`);

    await bp.evaluate(() => {
      stage.chart({
        chart: "bar",
        title: "Ledger whitespace notes",
        unit: "min",
        partial_note: "  ",
        truncated_note: "\n ",
        labels: ["Run 1", "Run 2", "Run 3"],
        series: [{ name: "CI", values: [2, 4, 6] }],
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After ledger ws", items: [{ label: "next" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const ledgerWsBack = await bp.textContent(".foot") || "";
    assert.ok(ledgerWsBack.includes("total 12 min · avg 4 min · peak Run 3") && !ledgerWsBack.includes("displayed "),
      `ledger bar with whitespace-only notes keeps unqualified total across Back: ${ledgerWsBack}`);

    // Stacked bar chart capped (>40 with omitted outlier) qualifies displayed subtotal/avg and marks legend sums with + ? across Back
    await bp.evaluate(() => {
      const labels = Array.from({ length: 41 }, (_, i) => `Run ${i + 1}`);
      const build = Array.from({ length: 40 }, () => 1).concat([100]);
      const review = Array.from({ length: 40 }, () => 2).concat([200]);
      stage.chart({
        chart: "bar",
        stacked: true,
        title: "Stacked capped",
        unit: "min",
        labels,
        series: [
          { name: "Build", values: build },
          { name: "Review", values: review },
        ],
      });
    });
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After stacked cap", items: [{ label: "next" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const stackCapFoot = await bp.textContent(".foot") || "";
    const stackCapLegend = await bp.textContent(".legend") || "";
    assert.ok(stackCapFoot.includes("Build: displayed subtotal 40 min · displayed avg 1 min")
      && stackCapFoot.includes("Review: displayed subtotal 80 min · displayed avg 2 min")
      && stackCapFoot.includes("showing 40 of 41")
      && !/\btotal 40 min/.test(stackCapFoot) && !/\btotal 80 min/.test(stackCapFoot),
      `capped stacked bar qualifies displayed subtotal and avg across Back: ${stackCapFoot}`);
    assert.ok(stackCapLegend.includes("40 min + ? Build") && stackCapLegend.includes("80 min + ? Review"),
      `capped stacked bar legend marks incomplete sums with + ?: ${stackCapLegend}`);

    // Capped bar chart with missing values and all-null values qualifies displayed coverage
    await bp.evaluate(() => {
      const labels = Array.from({ length: 41 }, (_, i) => `Run ${i + 1}`);
      const values = [null].concat(Array.from({ length: 39 }, () => 2), [100]);
      stage.chart({ chart: "bar", title: "Capped missing", unit: "min", labels, series: [{ name: "CI", values }] });
    });
    const capMissFoot = await bp.textContent(".foot") || "";
    assert.ok(capMissFoot.includes("displayed subtotal 78 min · displayed avg 2 min (39 of 40 displayed)") && capMissFoot.includes("showing 40 of 41"),
      `capped bar with missing value qualifies displayed coverage: ${capMissFoot}`);

    await bp.evaluate(() => {
      const labels = Array.from({ length: 41 }, (_, i) => `Run ${i + 1}`);
      const values = Array.from({ length: 41 }, () => null);
      stage.chart({ chart: "bar", title: "Capped all null", unit: "min", labels, series: [{ name: "CI", values }] });
    });
    const capNullFoot = await bp.textContent(".foot") || "";
    assert.ok(capNullFoot.includes("No measured observations (0 of 40 displayed)") && capNullFoot.includes("showing 40 of 41"),
      `capped all-null bar qualifies 0 of 40 displayed: ${capNullFoot}`);

    // Capped 289-point line chart with omitted first outlier (100 min) and partial line chart qualify "displayed peak" across Back
    await bp.evaluate(() => {
      const labels = Array.from({ length: 289 }, (_, i) => `Run ${i + 1}`);
      const values = [100].concat(Array.from({ length: 288 }, () => 4));
      stage.chart({ chart: "line", title: "CI outlier first", unit: "min", labels, series: [{ name: "CI", values }] });
    });
    const capLinePeakDirect = await bp.getAttribute("svg.chart", "aria-label") || "";
    assert.ok(capLinePeakDirect.includes("displayed peak 4 min") && !/, peak 4 min/.test(capLinePeakDirect),
      `capped 289-point line qualifies displayed peak: ${capLinePeakDirect}`);
    await bp.evaluate(() => stage.spec({ kind: "list", title: "After cap line peak", items: [{ label: "next" }] }));
    await bp.locator("#hist [data-go=back]").click();
    const capLinePeakBack = await bp.getAttribute("svg.chart", "aria-label") || "";
    assert.ok(capLinePeakBack.includes("displayed peak 4 min") && !/, peak 4 min/.test(capLinePeakBack),
      `capped 289-point line preserves displayed peak across Back: ${capLinePeakBack}`);

    await bp.evaluate(() => {
      stage.chart({ chart: "line", title: "Partial line", unit: "min", partial: true, labels: ["Mon", "Tue"], series: [{ name: "CI", values: [3, 5] }] });
    });
    const partialLineAria = await bp.getAttribute("svg.chart", "aria-label") || "";
    assert.ok(partialLineAria.includes("displayed peak 5 min") && !/, peak 5 min/.test(partialLineAria),
      `partial line chart qualifies displayed peak: ${partialLineAria}`);
    await bp.close();
  }
  console.log("stage ok"); await b.close();
})().catch(e => { console.error(e); process.exit(1); });
