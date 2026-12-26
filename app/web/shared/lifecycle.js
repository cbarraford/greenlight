// Shared lifecycle labels, owner words, move icons, and step title formatter (Center + Basement).
const STEP_NAMES = {mr_open:"Open MR", ci_green:"CI pending", no_conflicts:"Conflicts", verified:"Verify", review_bot:"Add review bot", milestone:"Set milestone",
  ready:"Undraft", threads:"Threads", approved:"Needs approval", merge:"Merge", review:"Your review", goal:"Goal", freeform:"Goal", done:"Done", error:"Error", parked:"Parked"};
const STEP_DONE = {mr_open: "Implement & open MR", ci_green: "CI green", no_conflicts: "No conflicts", verified: "Verified end to end", review_bot: "Review bot assigned", milestone: "Milestone set",
  ready: "Ready for review", threads: "Threads resolved", approved: "Approved", merge: "Merged", review: "Your review"};
const OWNER_SAY = {me: "you", greenlight: "greenlight", agent: "an agent", working: "an agent, working", ci: "CI", reviewers: "reviewers", author: "the author", dependency: "another MR"};
const MI = {review: "review", verify: "verify", threads: "threads", ci: "ci", conflicts: "conflict"};
const needYou = n => n === 1 ? "needs you" : "need you";
// GitHub calls it a PR, GitLab an MR: our own words, said the way the workspace's forge does. A list is GitHub's only when every row is; never pass it a title or a goal
const onGithub = p => Array.isArray(p) ? p.length > 0 && p.every(onGithub) : (p?.forge || p?.mr?.forge || (String(p?.mr?.ref || "")[0] === "#" ? "github" : "")) === "github";
const forgeSay = (p, text) => text && onGithub(p) ? String(text).replace(/\bMR(s?)\b/g, "PR$1").replace(/\bMerge request/g, "Pull request").replace(/\bmerge request/g, "pull request") : text;
const stepTitle = k => k.replace(/_/g, " ").replace(/^./, c => c.toUpperCase());
