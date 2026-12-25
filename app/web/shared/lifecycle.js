// Shared lifecycle labels, owner words, move icons, and step title formatter (Center + Basement).
const STEP_NAMES = {mr_open:"Open MR", ci_green:"CI pending", no_conflicts:"Conflicts", verified:"Verify", review_bot:"Add review bot", milestone:"Set milestone",
  ready:"Undraft", threads:"Threads", approved:"Needs approval", merge:"Merge", review:"Your review", goal:"Goal", freeform:"Goal", done:"Done", error:"Error", parked:"Parked"};
const STEP_DONE = {mr_open: "Implement & open MR", ci_green: "CI green", no_conflicts: "No conflicts", verified: "Verified end to end", review_bot: "Review bot assigned", milestone: "Milestone set",
  ready: "Ready for review", threads: "Threads resolved", approved: "Approved", merge: "Merged", review: "Your review"};
const OWNER_SAY = {me: "you", greenlight: "greenlight", agent: "an agent", working: "an agent, working", ci: "CI", reviewers: "reviewers", author: "the author", dependency: "another MR"};
const MI = {review: "review", verify: "verify", threads: "threads", ci: "ci", conflicts: "conflict"};
const needYou = n => n === 1 ? "needs you" : "need you";
const stepTitle = k => k.replace(/_/g, " ").replace(/^./, c => c.toUpperCase());
