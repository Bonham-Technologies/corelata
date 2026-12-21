import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

const TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"]; // as a11y.spec.ts

// CRL-253: the stack devstack serves on --groups-port, with project groups on. Each caller sends
// what the sign-in proxy would: the user and their groups (auth.groups_header).
const ANA = { "X-Remote-User": "ana", "X-Remote-Groups": "baltic-desk" };
const BO = { "X-Remote-User": "bo", "X-Remote-Groups": "other" };

test("a project created with a chosen group is hidden from callers outside it", async ({
  browser,
  playwright,
  baseURL,
}) => {
  const name = `Grouped ${Date.now()}`; // one database for every journey
  const context = await browser.newContext({ extraHTTPHeaders: ANA });
  const page = await context.newPage();
  await page.goto("/new");
  await page.getByRole("button", { name: "New project" }).click();
  await page.getByRole("textbox", { name: "Project name" }).fill(name);
  const group = page.getByRole("group", { name: "Who can open it" });
  await group.getByRole("checkbox", { name: "baltic-desk" }).check();
  await page.getByRole("button", { name: "Create" }).click();
  await expect(page.getByRole("heading", { name })).toBeVisible();
  // CRL-292: the project page says who can open it, and the sidebar marks it restricted in words
  await expect(page.getByRole("main")).toContainText("Open to: baltic-desk (and admins)");
  await expect(
    page
      .getByRole("navigation", { name: "Your projects" })
      .getByRole("link", { name: `${name} Restricted no reports yet` }),
  ).toBeVisible();
  const scan = await new AxeBuilder({ page }).withTags(TAGS).analyze();
  expect(scan.violations.map((v) => `${v.id}: ${v.help}`)).toEqual([]);
  const projectId = new URL(page.url()).searchParams.get("project");
  expect(projectId).toBeTruthy();

  const ana = context.request;
  const shown = await ana.get(`/api/projects/${projectId}`);
  expect(shown.status()).toBe(200);
  expect((await shown.json()).groups).toEqual(["baltic-desk"]);

  const bo = await playwright.request.newContext({ baseURL, extraHTTPHeaders: BO });
  const listed: { id: string }[] = await (await bo.get("/api/projects")).json();
  expect(listed.map((p) => p.id)).not.toContain(projectId);
  expect((await bo.get(`/api/projects/${projectId}`)).status()).toBe(404);
  await bo.dispose();
  await context.close();
});
