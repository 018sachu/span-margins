// Starts the GitHub "update" job on a timer, because GitHub's own schedule (cron in update.yml) is
// unreliable: it fired once in two weekdays. Cloudflare's Cron Triggers run on time, and each tick
// asks GitHub to run the workflow, exactly like pressing "Run workflow".
//
// The cron (trigger/wrangler.jsonc) ticks every 15 minutes on weekdays; a tick starts the job only inside
// one of WINDOWS below, set around NSE Clearing's SPAN files: 15 minutes before each file's usual time
// to 45 minutes after it. Once the day's end-of-day file is in, the update job ends
// straight away for the rest of the day unless a new MCX file was uploaded (the "gate" job in update.yml).
//
// Settings (trigger/wrangler.jsonc): REPO, WORKFLOW, BRANCH. Secret: GH_TOKEN, a fine-grained GitHub
// token for this repository only, with "Actions: Read and write". It's set from the GitHub secret
// GH_DISPATCH_TOKEN by .github/workflows/trigger.yml, so it never has to be typed into Cloudflare.

// IST, inclusive: [from, to, what NSE publishes then]
const WINDOWS = [
  ["06:00", "08:00", "i1, begin of day"],
  ["10:45", "11:45", "i2, ~11:00"],
  ["12:15", "13:15", "i3, ~12:30"],
  ["13:45", "14:45", "i4, ~14:00"],
  ["15:15", "16:15", "i5, ~15:30"],
  ["17:45", "19:00", "s, end of day, ~18:00; a later one comes with the 21:00 catch-up"],
  // one full NSE run, so a late end-of-day file and the next day's ban list are in the same evening
  ["20:55", "21:05", "21:00 NSE catch-up"],
  // MCX trades until late evening: update.yml runs these only if a new MCX file was uploaded
  ["19:15", "23:45", "MCX uploads only"],
];

const minutes = (hhmm) => Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3));

// The window this moment falls in, or undefined. IST is UTC+5:30 with no daylight saving.
function windowAt(date) {
  const ist = (date.getUTCHours() * 60 + date.getUTCMinutes() + 330) % 1440;
  return WINDOWS.find(([from, to]) => ist >= minutes(from) && ist <= minutes(to));
}

export default {
  async scheduled(event, env, ctx) {
    const w = windowAt(new Date(event.scheduledTime));
    if (!w) return; // between NSE files: nothing new to fetch
    ctx.waitUntil(dispatch(env, `${event.cron} (${w[2]})`));
  },
  // Visiting the worker's address only says what it is; it can't be used to start the job.
  async fetch() {
    return new Response("span-margins trigger: starts the GitHub update job every 15 minutes around each NSE SPAN file, on weekdays.\n", {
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
