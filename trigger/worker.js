// Starts the GitHub "update" job on a timer, because GitHub's own schedule (cron in update.yml) is
// unreliable: it fired once in two weekdays. Cloudflare's Cron Triggers run on time, and each tick
// asks GitHub to run the workflow, exactly like pressing "Run workflow".
//
// The cron (trigger/wrangler.jsonc) ticks every 15 minutes on weekdays; a tick starts the job only at one of
// the exact IST times in RUNS below, chosen around NSE Clearing's SPAN files (every started job costs GitHub
// Actions minutes, and the private repo's monthly allowance is limited). Once the day's end-of-day file is in,
// the update job ends straight away for the rest of the day (the "gate" job in update.yml).
// MCX files are not polled: after an upload with the PC uploader, press "Run workflow" (or push), which always runs.
//
// Settings (trigger/wrangler.jsonc): REPO, WORKFLOW, BRANCH. Secret: GH_TOKEN, a fine-grained GitHub
// token for this repository only, with "Actions: Read and write". It's set from the GitHub secret
// GH_DISPATCH_TOKEN by .github/workflows/trigger.yml, so it never has to be typed into Cloudflare.

// IST, exact times (quarter hours): [time, what NSE publishes around then]
const RUNS = [
  ["06:30", "i1, begin of day"],
  ["10:30", "before i2, ~11:00"],
  ["11:30", "i2"],
  ["12:30", "i3, ~12:30"],
  ["14:00", "i4, ~14:00"],
  ["14:15", "i4 / 2 PM file"],
  ["14:30", "i4 / 2 PM file"],
  ["15:00", "before i5, ~15:30"],
  ["17:30", "before the end-of-day file, ~18:00"],
  ["18:30", "s, end of day"],
  // one full NSE run, so a late end-of-day file and the next day's ban list are in the same evening
  ["21:00", "NSE catch-up"],
];

const minutes = (hhmm) => Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3));

// The run this moment is, or undefined. IST is UTC+5:30 with no daylight saving.
function windowAt(date) {
  const ist = (date.getUTCHours() * 60 + date.getUTCMinutes() + 330) % 1440;
  return RUNS.find(([at]) => ist === minutes(at));
}

export default {
  async scheduled(event, env, ctx) {
    const w = windowAt(new Date(event.scheduledTime));
    if (!w) return; // between NSE files: nothing new to fetch
    ctx.waitUntil(dispatch(env, `${event.cron} (${w[2]})`));
  },
  // Visiting the worker's address only says what it is; it can't be used to start the job.
  async fetch() {
    return new Response("span-margins trigger: starts the GitHub update job at set times around the NSE SPAN files, on weekdays.\n", {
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
    // auto: update.yml skips the run once today's end-of-day files are in (a "Run workflow" press doesn't)
    body: JSON.stringify({ ref: env.BRANCH || "main", inputs: { auto: "true" } }),
  });
  // GitHub answers 204 No Content when the run is queued
  console.log(`${cron}: ${r.status === 204 ? "update job started" : `GitHub said ${r.status}: ${await r.text()}`}`);
}
