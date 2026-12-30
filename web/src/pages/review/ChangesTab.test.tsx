import { screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ChangeCheck, RunProgress } from "../../api/types";
import { expectNoEngineWords } from "../../test/engine-words";
import {
  changeCheck,
  project,
  reportHtml,
  RUN_ID,
  runProgress,
  runTrace,
} from "../../test/fixtures";
import { renderApp, renderRoute } from "../../test/render";
import { server } from "../../test/server";
import { ProcessTab } from "./ProcessTab";

const ACCEPTED = runProgress({
  state: "completed",
  status: "clean",
  review: { decision: "accepted", at: "2026-10-13T11:00:00Z", note: "" },
});

function open(
  answer: () => Response,
  { run = ACCEPTED, checkable = true }: { run?: RunProgress; checkable?: boolean } = {},
) {
  server.use(
    http.get("*/api/projects", () =>
      HttpResponse.json([checkable ? { ...project, change_check: true } : project]),
    ),
    http.get(`*/api/runs/${RUN_ID}`, () => HttpResponse.json(run)),
    http.get(`*/api/runs/${RUN_ID}/report`, () => HttpResponse.text(reportHtml)),
    http.get(`*/api/runs/${RUN_ID}/findings`, () => HttpResponse.json([])),
    http.get(`*/api/runs/${RUN_ID}/changes`, answer),
  );
  renderApp(`/runs/${RUN_ID}/review?tab=changes`);
  return screen.findByRole("tabpanel");
}
const found = (check: ChangeCheck | null) => () => HttpResponse.json(check);

describe("the New sources tab of an accepted report (CRL-317)", () => {
  it("shows what the latest check found, with an update to start", async () => {
    await open(found(changeCheck));
    const list = await screen.findByRole("list", { name: /^What changes in/ });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    const panel = screen.getByRole("tabpanel");
    expect(panel).toHaveTextContent(`against ${changeCheck.sources[0]!.name}`);
    expect(within(panel).getByRole("link", { name: "Start an update" })).toHaveAttribute(
      "href",
      `/new?project=${project.id}&from=${RUN_ID}&changes=${changeCheck.check_id}`,
    );
    expectNoEngineWords(panel);
  });

  it("tells a check that found nothing from a report not checked yet", async () => {
    await open(found({ ...changeCheck, findings: [] }));
    expect(await screen.findByText(/^No change found/)).toBeInTheDocument();
  });

  it("points to the project when no new source was checked", async () => {
    await open(found(null));
    expect(await screen.findByText(/No new source has been checked/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Check new sources" })).toHaveAttribute(
      "href",
      `/new?project=${project.id}`,
    );
  });

  it("shows an error", async () => {
    await open(() => HttpResponse.json({ detail: "the database is away" }, { status: 503 }));
    expect(await screen.findByRole("alert")).toHaveTextContent("the database is away");
  });

  it.each([
    ["is not accepted", { run: runProgress({ state: "completed", status: "clean" }) }],
    ["is in a project that cannot be checked", { checkable: false }],
  ])("is absent when the report %s", async (_, options) => {
    await open(found(changeCheck), options);
    await screen.findByRole("link", { name: project.name });
    expect(screen.queryByRole("tab", { name: "New sources" })).toBeNull();
    expect(screen.getByRole("tab", { name: "Claims" })).toHaveAttribute("aria-selected", "true");
  });
});

it("keeps the check an update came from in the Process tab, with no update to start there", async () => {
  const trace = { ...runTrace, summary: { ...runTrace.summary, change_check: changeCheck } };
  server.use(http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)));
  renderRoute(<ProcessTab runId={RUN_ID} />, "/");
  expect(
    await screen.findByRole("heading", { name: "New sources checked before this update" }),
  ).toBeInTheDocument();
  expect(screen.getByRole("list", { name: /^What changes in/ })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Start an update" })).toBeNull();
});
