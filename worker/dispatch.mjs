// Starts the daily workflow through workflow_dispatch. GitHub's own schedule event ran hours late,
// and a late run picked the wrong edition date.

// The value of the workflow's "run" input for each cron in wrangler.toml.
const RUNS = { "5 11 * * *": "regular", "5 14 * * *": "backstop" };

// DD-MM-AAAA in Brasília, as scripts/dates.py expects.
export function brasiliaDate(time) {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-GB", {
      timeZone: "America/Sao_Paulo",
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
    })
      .formatToParts(time)
      .map(({ type, value }) => [type, value]),
  );
  return `${parts.day}-${parts.month}-${parts.year}`;
}

export default {
  async scheduled(controller, env) {
    const run = RUNS[controller.cron];
    if (!run) {
      throw new Error(`Cron ${controller.cron} is missing from RUNS`);
    }
    if (!env.GITHUB_ACTIONS_TOKEN) {
      throw new Error("Secret GITHUB_ACTIONS_TOKEN is missing");
    }

    // The date comes from the nominal time, so a delayed run still collects the edition it was meant for.
    const date = brasiliaDate(new Date(controller.scheduledTime));
    const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/clipping.yml/dispatches`;
    const response = await fetch(url, {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${env.GITHUB_ACTIONS_TOKEN}`,
        "Content-Type": "application/json",
        "User-Agent": "clipping-atos-snas-dispatch",
        "X-GitHub-Api-Version": "2022-11-28",
      },
      body: JSON.stringify({ ref: "main", inputs: { date, run } }),
      signal: AbortSignal.timeout(15_000),
    });
    if (!response.ok) {
      throw new Error(`GitHub answered HTTP ${response.status} to the ${run} run of ${date}: ${await response.text()}`);
    }
    console.log(`GitHub accepted the ${run} run of ${date} (HTTP ${response.status})`);
  },
};
