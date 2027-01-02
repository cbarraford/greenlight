const SESSION_OK = s => typeof s === "string" && /^mc-[\w-]{1,64}$/.test(s);  // App.swift resumeOf, and its open
function connectLiveSession(w){
  const session = w.resume?.session;
  if (SESSION_OK(session)) return session;
  return Array.isArray(w.agentSessions) && w.agentSessions.find(SESSION_OK) || "";
}
const SESSION_ID_OK = s => typeof s === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(s);  // App.swift resumeOf
const RESUME_ID = HARNESS_RESUME_ID;
const LOGIN_VAR = HARNESS_LOGIN_VAR;  // scripts/subscriptions.py
const HOME_OK = d => typeof d === "string" && /^(?:~|\/[\p{L}\p{M}\p{Nd}_./@+-]{1,300})$/u.test(d) && !d.includes("..");  // it's typed in a shell; App.swift resumeOf
// cmd under the login whose directory home is (a session is only in its own login's); no home: as the shell has it; "~": the CLI's own
// default, which an empty variable means to both (naming ~/.claude opens Claude's first-run setup)
const withLogin = (harness, home, cmd) => !home ? cmd : HOME_OK(home) && Object.hasOwn(LOGIN_VAR, harness) ? `env ${LOGIN_VAR[harness]}=${home === "~" ? "" : home} ${cmd}` : "";
const HARNESS_ALIAS = HARNESS_ALIASES_GEN;
