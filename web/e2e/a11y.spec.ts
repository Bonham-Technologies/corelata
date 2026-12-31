import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { PORT_TEXT, startRun } from "./support";

// CRL-50: every screen the journeys visit passes axe's WCAG 2.0/2.1 A and AA rules and its
// best-practice rules (among them `region`: all content sits in a landmark), in both themes.
// The first customer needs Section 508 / WCAG 2.1 AA; this keeps a regression from shipping.

const TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"];

/** Fails with each violated rule, its impact and the nodes it names. Below 900 px the sidebar, and
 * the version line in it, shows only while open: pass `sidebarShut` to scan without it. */
async function expectAccessible(page: Page, screen: string, { sidebarShut = false } = {}) {
  // the version line renders once the API answers; scan it, in a landmark, every time
  if (!sidebarShut) await expect(page.getByRole("contentinfo", { name: "Version" })).toBeVisible();
  const { violations } = await new AxeBuilder({ page }).withTags(TAGS).analyze();
  const found = violations.map(
    (v) =>
      `${v.id} (${v.impact}): ${v.help} at ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`,
  );
  expect(found, `axe violations on ${screen}`).toEqual([]);
}

async function chooseTheme(page: Page, theme: "light" | "dark") {
  await page.addInitScript((choice) => localStorage.setItem("corelata.theme", choice), theme);
}

type Progress = { state: string; stages: { stage: string }[] } & Record<string, unknown>;

const TERMINAL = new Set(["completed", "gate_rejected", "failed", "cancelled"]);

/** The run's progress once it has ended, polled through the API. */
async function settled(request: APIRequestContext, runId: string) {
  let progress: Progress | undefined;
  await expect
    .poll(
      async () => {
        progress = await (await request.get(`/api/runs/${runId}`)).json();
        return TERMINAL.has(progress!.state);
      },
      { timeout: 90_000 },
    )
    .toBe(true);
  return progress!;
}

/** A completed run's progress. */
async function completedRun(request: APIRequestContext, label: string) {
  const { runId } = await startRun(request, { label, maxIterations: 0 });
  const progress = await settled(request, runId);
  expect(progress.state, `${label}: the run's end`).toBe("completed");
  return progress;
}

/** A run a stop ended before its report was written. The worker honours a stop between steps,
 * so one asked for at once nearly always lands; on a machine slow enough for the run to finish
 * first (the stop is refused, or comes after the last step) another run is started, so the outcome
 * never rests on a race. */
async function stoppedRun(request: APIRequestContext, label: string) {
  for (let attempt = 1; attempt <= 5; attempt++) {
    const named = `${label} (try ${attempt})`;
    const run = await startRun(request, { label: named, maxIterations: 0 });
    const stop = await request.post(`/api/runs/${run.runId}/cancel`);
    expect([200, 409], `${named}: the stop's answer`).toContain(stop.status());
    if ((await settled(request, run.runId)).state === "cancelled") return run;
  }
  throw new Error(`${label}: five runs finished before a stop reached them`);
}

/** A project's row in the sidebar. */
function projectLink(page: Page, projectId: string) {
  return page
    .getByRole("navigation", { name: "Your projects" })
    .locator(`a[href="/new?project=${projectId}"]`);
}

/** Holds the page's view of a run at the drafting step: the run's own progress and its event
 * stream answer with a snapshot made from the finished run's first two stages, and the project
 * list counts it as writing, as the sidebar would show it. The synthetic model finishes a run in
 * seconds, so the browser is shown a frozen copy instead of racing it. */
async function holdWriting(page: Page, finished: Progress) {
  const writing = {
    ...finished,
    state: "drafting",
    status: null,
    review: null,
    finished_at: null,
    stages: finished.stages.filter((s) => s.stage === "ingesting" || s.stage === "gating"),
  };
  const runId = finished["run_id"] as string;
  const projectId = finished["project_id"] as string;
  await page.route(`**/api/runs/${runId}`, (route) => route.fulfill({ json: writing }));
  await page.route(`**/api/runs/${runId}/events`, (route) =>
    route.fulfill({
      contentType: "text/event-stream",
      body: `retry: 3000\n\nevent: progress\ndata: ${JSON.stringify(writing)}\n\n`,
    }),
  );
  await page.route("**/api/projects", async (route) => {
    const projects: Record<string, unknown>[] = await (await route.fetch()).json();
    const json = projects.map((p) =>
      p["id"] === projectId
        ? {
            ...p,
            reports_writing: 1,
            reports_to_review: 0,
            latest_run: { run_id: runId, state: "drafting", status: null, decision: null },
          }
        : p,
    );
    await route.fulfill({ json });
  });
}

type Weighed = { claims: { id: string }[]; alternatives: Record<string, unknown>[] };

/** CRL-149: the run's report as a pack with the `hypotheses_matrix` section delivers it. The
 * devstack's pack has no such section, so the matrix is made here from the report's own claims:
 * its alternatives each have an inconsistent claim, and one more alternative is flagged as having
 * no discriminating evidence. */
async function withHypothesesMatrix(page: Page, runId: string) {
  await page.route(`**/api/runs/${runId}/exports/report.json`, async (route) => {
    const report: Weighed = await (await route.fetch()).json();
    const ids = report.claims.map((c) => c.id);
    const json = {
      ...report,
      main_judgment_evidence: { consistent: ids.slice(0, 2), inconsistent: [] },
      alternatives: [
        ...report.alternatives.map((a) => ({ ...a, inconsistent: ids.slice(0, 1) })),
        {
          hypothesis: "Traffic moves to another port.",
          assessment: "Remote.",
          no_discriminating_evidence: true,
        },
      ],
    };
    await route.fulfill({ json });
  });
}

for (const theme of ["light", "dark"] as const) {
  test(`every screen passes axe in the ${theme} theme`, async ({ page, request }) => {
    await chooseTheme(page, theme);
    // Home, then the new-report screen it leads to. The e2e files run in order on one fresh
    // stack and this one comes first, so the light pass also scans the empty sidebar.
    await page.goto("/");
    await expect(page).toHaveURL(/\/new$/);
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
    await expect(page.getByRole("heading", { name: "New report" })).toBeVisible();
    await expectAccessible(page, `/new (${theme})`);

    const { projectId, runId } = await startRun(request, {
      label: `Accessibility ${theme}`,
      maxIterations: 0,
    });
    await page.goto(`/new?project=${projectId}`);
    await expect(page.getByText("port.txt").first()).toBeVisible();
    await expectAccessible(page, `/new?project= (${theme})`);

    await page.goto(`/runs/${runId}`);
    await expect(page.getByRole("list", { name: "Steps" })).toBeVisible();
    await expect(page.getByRole("link", { name: "Review the report" })).toBeVisible({
      timeout: 90_000,
    });
    await expectAccessible(page, `/runs/:id (${theme})`);

    await page.goto(`/runs/${runId}/review`);
    await expect(page.frameLocator('iframe[title="Report"]').locator("h1")).toBeVisible();
    await expect(page.getByRole("list", { name: "Claims" })).toBeVisible();
    await expectAccessible(page, `/runs/:id/review (${theme})`);

    await page.goto("/settings");
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await expectAccessible(page, `/settings (${theme})`);

    await page.goto("/no/such/page");
    await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
    await expectAccessible(page, `not found (${theme})`);
  });
}

// CRL-71: the states a click, a live run or a narrow window reach, which the screens above do not.
for (const theme of ["light", "dark"] as const) {
  test(`the review's tabs, dialogs and menu pass axe in the ${theme} theme`, async ({
    page,
    request,
  }) => {
    await chooseTheme(page, theme);
    const { run_id: runId } = await completedRun(request, `Review dialogs ${theme}`);
    await withHypothesesMatrix(page, runId as string);
    await page.goto(`/runs/${runId}/review`);
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
    await expect(page.frameLocator('iframe[title="Report"]').locator("h1")).toBeVisible();
    await expect(page.getByRole("list", { name: "Claims" })).toBeVisible();
    await page.getByRole("list", { name: "Claims" }).getByRole("button").first().click();
    await expect(
      page
        .getByRole("region", { name: /^Evidence for / })
        .locator("mark")
        .first(),
    ).toBeVisible();
    await expectAccessible(page, `the Claims tab with a quoted passage (${theme})`);
    // CRL-315: a cited passage opened in its source, by keyboard
    await page
      .getByRole("button", { name: /^Show in context/ })
      .first()
      .press("Enter");
    const around = page.getByRole("list", { name: /^Passages around / });
    await expect(around.getByText(/^Cited by claim /).first()).toBeVisible();
    await expect(around.locator("mark").first()).toBeVisible();
    await expectAccessible(page, `a cited passage in context (${theme})`);
    await page
      .getByRole("button", { name: /^Hide context/ })
      .first()
      .press("Enter");
    await expect(around).toBeHidden();
    // CRL-145: the verifier's verdicts, and the list filtered to the claims it doubts
    await expect(page.getByRole("region", { name: /^Evidence for / })).toContainText(
      "by its passages, the verifier says:",
    );
    await page.getByRole("checkbox", { name: /^Only claims not fully supported/ }).check();
    await expect(page.getByRole("list", { name: "Claims" })).toContainText("Partly supported");
    await expectAccessible(page, `the Claims tab filtered to doubtful claims (${theme})`);
    await page.getByRole("checkbox", { name: /^Only claims not fully supported/ }).uncheck();
    // CRL-160: the claim review, before a mark and with a disputed one and its comment
    const claimReview = page.getByRole("region", { name: /^Your review of claim / });
    await expect(claimReview.getByRole("status")).toHaveText("Not marked yet");
    await expectAccessible(page, `the claim review (${theme})`);
    await claimReview.getByRole("textbox", { name: "Comment" }).fill("Which shippers say so?");
    await claimReview.getByRole("button", { name: "Mark disputed" }).click();
    await expect(claimReview.getByRole("status")).toHaveText(/^Disputed/);
    await expect(claimReview.getByRole("button", { name: "Mark disputed" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await expectAccessible(page, `the claim review with a disputed mark (${theme})`);

    // CRL-149: the hypotheses matrix, one row per claim and one column per hypothesis
    await page.getByRole("tab", { name: "Hypotheses" }).click();
    const matrix = page.getByRole("table", { name: "Hypotheses by evidence" });
    await expect(matrix.getByRole("cell", { name: "Inconsistent" }).first()).toBeVisible();
    await expect(matrix).toContainText("No discriminating evidence");
    await expectAccessible(page, `the Hypotheses tab (${theme})`);

    await page.getByRole("tab", { name: "Standards" }).click();
    await expect(page.getByRole("tabpanel").locator(".rule").first()).toBeVisible();
    await expectAccessible(page, `the Standards tab (${theme})`);
    await page.getByRole("tab", { name: "Process" }).click();
    await expect(page.getByRole("table", { name: "Stage timeline" })).toBeVisible();
    // CRL-171: the passages the dev stack's ranker chose, each named by its source (CRL-233)
    const ranked = page.getByRole("table", { name: "Passages chosen by fake-model" });
    await expect(ranked).toBeVisible();
    await expect(ranked.locator(".ranked-line").first()).toBeVisible();
    await expect(ranked).toContainText("port.txt · src1/u");
    // CRL-280: the dev stack's challenger argues against each key judgment
    await expect(
      page.getByRole("heading", { name: "Counter-cases to the key judgments" }),
    ).toBeVisible();
    await expectAccessible(page, `the Process tab (${theme})`);
    await page.getByRole("tab", { name: "Sources" }).click();
    await expect(page.getByRole("table", { name: "Sources" })).toContainText("port.txt");
    await expectAccessible(page, `the Sources tab (${theme})`);

    await page.getByRole("button", { name: "Download" }).click();
    await expect(page.getByRole("menu", { name: "Download" }).getByRole("menuitem")).toHaveCount(5);
    await expect(page.getByRole("menuitem").first()).toBeFocused();
    await expectAccessible(page, `the open Download menu (${theme})`);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("menu", { name: "Download" })).toBeHidden();

    await page.getByRole("button", { name: "Return with note…" }).click();
    const back = page.getByRole("dialog", { name: "Return the report to the writer" });
    await expect(back.getByRole("textbox", { name: "Note for the writer" })).toBeFocused();
    await expectAccessible(page, `the Return dialog (${theme})`);
    await back.getByRole("button", { name: "Cancel" }).click();
    await expect(back).toBeHidden();

    await page.getByRole("button", { name: "Help", exact: true }).click();
    const help = page.getByRole("dialog", { name: "Help" });
    await expect(help.getByRole("heading", { name: "Help" })).toBeFocused();
    await expectAccessible(page, `the Help dialog (${theme})`);
    await help.getByRole("button", { name: "Close" }).click();
    await expect(help).toBeHidden();
  });

  test(`a run while writing, a stopped run and the narrow sidebar pass axe in the ${theme} theme`, async ({
    page,
    request,
  }) => {
    await chooseTheme(page, theme);
    const held = await completedRun(request, `Writing ${theme}`);
    const stopped = await stoppedRun(request, `Stopped ${theme}`);

    await holdWriting(page, held);
    await page.goto(`/runs/${held["run_id"]}`);
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
    await expect(page.getByRole("heading", { name: "Writing the report" })).toBeVisible();
    await expect(
      page.getByRole("list", { name: "Steps" }).locator('[aria-current="step"]'),
    ).toHaveCount(1);
    await expect(projectLink(page, held["project_id"] as string)).toHaveAccessibleName(/ writing$/);
    await expectAccessible(page, `/runs/:id while writing (${theme})`);

    await page.getByRole("button", { name: "Stop writing…" }).click();
    const stop = page.getByRole("dialog", { name: "Stop this report?" });
    await expect(stop.getByRole("button", { name: "Keep going" })).toBeFocused();
    await expectAccessible(page, `the Stop dialog (${theme})`);
    await stop.getByRole("button", { name: "Keep going" }).click();
    await expect(stop).toBeHidden();
    await page.unrouteAll();

    await page.goto(`/runs/${stopped.runId}`);
    await expect(
      page.getByRole("heading", { name: "Stopped before the report was written." }),
    ).toBeVisible();
    await expect(page.getByRole("region", { name: "Outcome" })).toBeVisible();
    await expectAccessible(page, `a stopped run's outcome (${theme})`);

    await page.setViewportSize({ width: 600, height: 800 });
    await page.goto(`/new?project=${stopped.projectId}`);
    await expect(page.getByText("port.txt").first()).toBeVisible();
    await page.getByRole("button", { name: "Your projects" }).click();
    await expect(page.getByRole("link", { name: "+ New report" })).toBeFocused();
    await expect(projectLink(page, stopped.projectId)).toBeVisible();
    await expectAccessible(page, `the sidebar overlay at 600 px (${theme})`);
  });
}

// CRL-324: six sources, two sharing passages and one a transcript, so the Sources tab has its
// overlap notes and processing line, and a message whose attachment was not read, so it has an
// upload notice (CRL-325). The table scrolls inside its pane, never the page, and a
// source's reference has room to read as text.
const MANY_SOURCES = [
  { name: "port.txt", mimeType: "text/plain", text: PORT_TEXT },
  {
    name: "varna-harbour-master-quarterly-bulletin.txt",
    mimeType: "text/plain",
    text: `${PORT_TEXT}\n\nThe harbour master publishes these figures every quarter.`,
  },
  {
    name: "briefing.vtt",
    mimeType: "text/vtt",
    text: "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nThe new terminal at Varna opens in 2027.\n",
  },
  {
    name: "rail.eml",
    mimeType: "message/rfc822",
    text: [
      "From: desk@example.test",
      "To: port@example.test",
      "Subject: Rail",
      "MIME-Version: 1.0",
      'Content-Type: multipart/mixed; boundary="b"',
      "",
      "--b",
      "Content-Type: text/plain; charset=utf-8",
      "",
      "The rail report covers the routes that serve the port of Varna in 2026.",
      "--b",
      "Content-Type: application/octet-stream",
      'Content-Disposition: attachment; filename="routes.bin"',
      "",
      "routes",
      "--b--",
      "",
    ].join("\r\n"),
  },
  ...["road", "weather"].map((name) => ({
    name: `${name}.txt`,
    mimeType: "text/plain",
    text: `The ${name} report covers the routes that serve the port of Varna in 2026.`,
  })),
];

for (const theme of ["light", "dark"] as const) {
  test(`the Sources tab of a run with many sources fits its pane in the ${theme} theme`, async ({
    page,
    request,
  }) => {
    await chooseTheme(page, theme);
    const { runId } = await startRun(request, {
      label: `Many sources ${theme}`,
      maxIterations: 0,
      uploads: MANY_SOURCES,
    });
    expect((await settled(request, runId)).state).toBe("completed");
    for (const width of [1440, 1280, 375]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(`/runs/${runId}/review?tab=sources`);
      await page.getByRole("tab", { name: "Sources" }).click();
      const table = page.getByRole("table", { name: "Sources" });
      await expect(table).toContainText("inferred by model"); // the report's references are in
      await expect(table).toContainText(/shares \d+ passages? with/);
      await expect(table).toContainText("recorded by Corelata");
      const notices = table.getByRole("row", { name: /^Upload notices/ });
      await expect(notices).toContainText("1 attachment was not read");
      const sideways = await page.evaluate(() => {
        const root = document.documentElement;
        return root.scrollWidth - root.clientWidth;
      });
      expect(sideways, `the page does not scroll sideways at ${width} px`).toBeLessThanOrEqual(0);
      const line = (await table.locator(".reference-line").first().boundingBox())!;
      expect(line.width, `the width of a reference line at ${width} px`).toBeGreaterThan(240);
      await expectAccessible(page, `the Sources tab with many sources at ${width} px (${theme})`, {
        sidebarShut: width < 900,
      });
    }
  });
}

type Box = { x: number; y: number; width: number; height: number };

const overlaps = (a: Box, b: Box) =>
  a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;

const extent = (b: Box) =>
  `x ${Math.round(b.x)}..${Math.round(b.x + b.width)}, y ${Math.round(b.y)}..${Math.round(b.y + b.height)}`;

// CRL-129, WCAG 1.4.10 Reflow: 400% zoom of a 1280 x 1024 window is a 320 x 256 CSS px viewport.
// Every control in the top bar sits inside the bar and clear of the others, nothing below the bar
// runs under it, the sidebar button stays in view and usable with the overlay open, and the page
// never scrolls sideways. A signed-in user with a long name and Sign out are the widest top bar.
test("the top bar reflows at 320 px (400% zoom)", async ({ page, request }) => {
  await page.route("**/api/system/info", async (route) => {
    const info = await (await route.fetch()).json();
    await route.fulfill({
      json: { ...info, user: "analyst.longname@example.gov", logout_url: "/oauth2/sign_out" },
    });
  });
  await page.setViewportSize({ width: 320, height: 256 });
  const { runId } = await startRun(request, { label: "Reflow", maxIterations: 0 });
  await page.goto(`/runs/${runId}`);
  const bar = page.locator("header.topbar");
  const toggle = page.getByRole("button", { name: "Your projects" });
  const controls = {
    "Your projects": toggle,
    brand: bar.getByRole("link", { name: "Corelata" }),
    theme: bar.getByRole("button", { name: /^Switch to the / }),
    Help: bar.getByRole("button", { name: "Help", exact: true }),
    Settings: bar.getByRole("link", { name: "Settings" }),
    user: bar.getByText("analyst.longname@example.gov"),
    "Sign out": bar.getByRole("button", { name: "Sign out" }),
  };
  await expect(controls["Sign out"]).toBeVisible();
  const crumb = page.getByRole("navigation", { name: "Breadcrumb" });
  await expect(crumb).toBeVisible();

  const barBox = (await bar.boundingBox())!;
  const boxes: [string, Box][] = [];
  for (const [name, control] of Object.entries(controls)) {
    const box = (await control.boundingBox())!;
    const inside =
      box.x >= barBox.x &&
      box.y >= barBox.y &&
      box.x + box.width <= barBox.x + barBox.width &&
      box.y + box.height <= barBox.y + barBox.height;
    expect(inside, `${name} (${extent(box)}) sits inside the bar (${extent(barBox)})`).toBe(true);
    for (const [other, otherBox] of boxes) {
      expect(overlaps(box, otherBox), `${name} (${extent(box)}) clear of ${other}`).toBe(false);
    }
    boxes.push([name, box]);
  }
  const barBottom = barBox.y + barBox.height;
  for (const [name, below] of [
    ["main", page.locator("main")],
    ["the breadcrumb", crumb],
  ] as const) {
    const box = (await below.boundingBox())!;
    expect(
      box.y,
      `${name} (${extent(box)}) starts below the bar (${extent(barBox)})`,
    ).toBeGreaterThanOrEqual(barBottom);
  }
  const sideways = await page.evaluate(() => {
    const root = document.documentElement;
    return root.scrollWidth - root.clientWidth;
  });
  expect(sideways, "the page does not scroll sideways").toBe(0);
  await expectAccessible(page, "the run page at 320 px", { sidebarShut: true });

  await toggle.click();
  await expect(page.getByRole("link", { name: "+ New report" })).toBeFocused();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  const sidebar = (await page.locator(".sidebar").boundingBox())!;
  expect(
    sidebar.y,
    `the open sidebar (${extent(sidebar)}) starts below the bar (${extent(barBox)})`,
  ).toBeGreaterThanOrEqual(barBottom);
  const onTop = await toggle.evaluate((button) => {
    const r = button.getBoundingClientRect();
    return button.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
  });
  expect(onTop, "nothing covers the sidebar button while the sidebar is open").toBe(true);
  await expectAccessible(page, "the sidebar overlay at 320 px");
  await toggle.click();
  await expect(page.locator(".sidebar")).toBeHidden();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
});
