const SESSION_OK = s => typeof s === "string" && /^mc-[\w-]{1,64}$/.test(s);  // App.swift resumeOf, and its open
const SESSION_ID_OK = s => typeof s === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(s);  // App.swift resumeOf
const RESUME_ID = {claude: id => `claude --resume ${id}`, codex: id => `codex resume ${id}`, opencode: id => `opencode -s ${id}`, gemini: id => `gemini --resume ${id}`, pi: id => `pi --session ${id}`, agy: id => `agy --resume ${id}`};
const HARNESS_ALIAS = {antigravity: "agy", "claude-code": "claude", "claude code": "claude", "gemini-cli": "gemini"};
