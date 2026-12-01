// Starts the GitHub "update" job on a timer, because GitHub's own schedule (cron in update.yml) is
// unreliable: it fired once in two weekdays. Cloudflare's Cron Triggers run on time, and each tick
// asks GitHub to run the workflow, exactly like pressing "Run workflow".
//
// Settings (trigger/wrangler.jsonc): REPO, WORKFLOW, BRANCH. Secret: GH_TOKEN, a fine-grained GitHub
// token for this repository only, with "Actions: Read and write". It's set from the GitHub secret
// GH_DISPATCH_TOKEN by .github/workflows/trigger.yml, so it never has to be typed into Cloudflare.

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatch(env, event.cron));
  },
  // Visiting the worker's address only says what it is; it can't be used to start the job.
  async fetch() {
    return new Response("span-margins trigger: starts the GitHub update job every 30 minutes on weekdays.\n", {
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};

async function dispatch(env, cron) {
  if (!env.GH_TOKEN) {
    console.log("GH_TOKEN is not set: add the GH_DISPATCH_TOKEN secret in GitHub and run the trigger workflow");
    return;
  }
  const url = `https://api.github.com/repos/${env.REPO}/actions/workflows/${env.WORKFLOW}/dispatches`;
  const r = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "span-margins-trigger",
    },
    body: JSON.stringify({ ref: env.BRANCH || "main" }),
  });
  // GitHub answers 204 No Content when the run is queued
  console.log(`${cron}: ${r.status === 204 ? "update job started" : `GitHub said ${r.status}: ${await r.text()}`}`);
}
