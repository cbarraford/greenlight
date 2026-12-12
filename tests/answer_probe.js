// The stream's revisions describe the original board, without the probe.
// Let mc.update compare content for both single-host and merged frames.
mc.update = s => __upd(s.pucks ? {
  ...s, rev: undefined, halves: s.halves?.map(h => ({...h, rev: undefined})),
  pucks: [...s.pucks.filter(p => p.name !== __probe.name), __probe]
} : s);
