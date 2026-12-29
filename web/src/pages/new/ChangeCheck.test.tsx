import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { DiscoveryView } from "../../api/types";
import { decodeSelection, SELECTION_PARAM } from "../../lib/selection";
import { deferred } from "../../test/deferred";
import { expectNoEngineWords } from "../../test/engine-words";
import {
  changeCheck,
  checkView,
  noRuns,
  packs,
  project,
  RUN_ID,
  runProgress,
  sources,
} from "../../test/fixtures";
import { renderApp } from "../../test/render";
import { server } from "../../test/server";

const [PORT, LETTER] = [sources[0]!, sources[1]!];
const CHECK_ID = changeCheck.check_id;
const REPORT = changeCheck.reports[0]!;
const card = () => screen.getByRole("region", { name: "Accepted reports" });
const button = () => screen.findByRole("button", { name: "What does this change?" });

function serve({ checkable = true, view = checkView() } = {}) {
  server.use(
    http.get("*/api/projects", () =>
      HttpResponse.json([checkable ? { ...project, change_check: true } : project]),
    ),
    http.get(`*/api/projects/${project.id}/sources`, () => HttpResponse.json(sources)),
    http.get("*/api/runs", () => HttpResponse.json(noRuns)),
    http.get("*/api/packs", () => HttpResponse.json(packs)),
    http.get(`*/api/discoveries/${CHECK_ID}`, () => HttpResponse.json(view)),
  );
}

describe("What does this change? (CRL-317)", () => {
  it("is absent until the project has an accepted report that can be checked", async () => {
    serve({ checkable: false });
    renderApp(`/new?project=${project.id}`);
    await screen.findByRole("heading", { name: project.name });
    expect(screen.queryByRole("button", { name: "What does this change?" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Accepted reports" })).toBeNull();
  });

  it("checks the selected sources and lists what they change, with an update to start", async () => {
    serve();
    let body: unknown;
    server.use(
      http.post("*/api/discoveries", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json(checkView({ state: "created", reports: null, changes: null }), {
          status: 202,
        });
      }),
    );
    const { router, user } = renderApp(`/new?project=${project.id}&sources=${LETTER.id}`);
    await user.click(await button());
    const list = await screen.findByRole("list", { name: `What changes in ${REPORT.title}` });
    expect(body).toEqual({ project_id: project.id, source_ids: [LETTER.id], kind: "changes" });
    expect(new URLSearchParams(router.state.location.search).get("check")).toBe(CHECK_ID);
    expect(screen.getByRole("heading", { name: "What these sources change" })).toHaveFocus();
    expect(card()).toHaveTextContent(`Sources checked: ${LETTER.name}`);
    const [contradicted, observed] = within(list).getAllByRole("listitem");
    expect(contradicted).toHaveTextContent("Contradicts · key judgment 1 (moderate confidence)");
    expect(contradicted).toHaveTextContent("Varna will add grain capacity in 2027.");
    expect(contradicted).toHaveTextContent("The second terminal is cancelled.");
    expect(contradicted).toHaveTextContent(`${LETTER.name} · paragraph 1`);
    expect(contradicted).toHaveTextContent(
      "Why: The terminal the judgment rests on will not be built.",
    );
    expect(contradicted).not.toHaveTextContent("Watched for");
    expect(observed).toHaveTextContent("Indicator observed · key judgment 1");
    expect(observed).toHaveTextContent("Watched for: The port authority drops the tender.");
    expect(observed).toHaveTextContent("Reads as an instruction to an AI system");
    expect(card()).toHaveTextContent("Nothing found on its other key judgment.");
    expect(screen.getByRole("link", { name: REPORT.title })).toHaveAttribute(
      "href",
      `/runs/${RUN_ID}/review?tab=changes`,
    );
    expect(screen.getByRole("link", { name: "Start an update" })).toHaveAttribute(
      "href",
      `/new?project=${project.id}&from=${RUN_ID}&changes=${CHECK_ID}`,
    );
    expectNoEngineWords(card());
  });

  it("says so when nothing was found, and when a report was not read", async () => {
    const unread = { ...REPORT, run_id: "r-old", title: "Older", cut: true };
    serve({ view: checkView({ reports: [REPORT, unread], changes: [] }) });
    renderApp(`/new?project=${project.id}&check=${CHECK_ID}`);
    expect(await screen.findByRole("region", { name: REPORT.title })).toHaveTextContent(
      "No change found",
    );
    expect(screen.getByRole("region", { name: "Older" })).toHaveTextContent("Not checked");
    expect(screen.queryByRole("link", { name: "Start an update" })).toBeNull();
    // read from the URL: the heading does not take the focus
    expect(screen.getByRole("heading", { name: "What these sources change" })).not.toHaveFocus();
    expectNoEngineWords(card());
  });

  it.each<[string, Partial<DiscoveryView>, string]>([
    ["waits", { state: "created" }, "Waiting for Corelata to start looking…"],
    ["works", { state: "running" }, "Checking the selected sources against the accepted reports…"],
  ])("says where the check stands while it %s", async (_, state, text) => {
    serve({ view: checkView({ ...state, reports: null, changes: null }) });
    renderApp(`/new?project=${project.id}&check=${CHECK_ID}`);
    const status = await screen.findByRole("status", { name: "What these sources change" });
    await waitFor(() => expect(status).toHaveTextContent(text));
  });

  it("shows why a check failed, and a check that could not start", async () => {
    serve({ view: checkView({ state: "failed", error: null }) });
    server.use(
      http.post("*/api/discoveries", () =>
        HttpResponse.json({ detail: "the project has no accepted report" }, { status: 422 }),
      ),
    );
    const { user } = renderApp(`/new?project=${project.id}&check=${CHECK_ID}`);
    expect(await screen.findByRole("alert")).toHaveTextContent("The sources could not be checked.");
    await user.click(await button());
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("the project has no accepted report"),
    );
  });

  it("needs a source", async () => {
    serve();
    renderApp(`/new?project=${project.id}&pick=i`);
    expect(await button()).toBeDisabled();
    expect(card()).toHaveTextContent("Select at least one source to check.");
  });
});

describe("starting an update (CRL-317)", () => {
  const EARLIER = runProgress({ state: "completed", source_ids: [PORT.id] });
  const link = `/new?project=${project.id}&from=${RUN_ID}&changes=${CHECK_ID}`;
  const chosen = (search: string) => [
    ...decodeSelection(new URLSearchParams(search).get(SELECTION_PARAM)!, [PORT.id, LETTER.id]),
  ];
  const line = () => screen.findByRole("status", { name: "Update" });

  function serveUpdate(view = checkView()) {
    serve({ view });
    const sent: Record<string, unknown>[] = [];
    server.use(
      http.get(`*/api/runs/${RUN_ID}`, () => HttpResponse.json(EARLIER)),
      http.post("*/api/runs", async ({ request }) => {
        sent.push((await request.json()) as Record<string, unknown>);
        return HttpResponse.json(EARLIER, { status: 202 });
      }),
    );
    return sent;
  }

  it("selects the earlier report's sources and the new ones, once both are read, and sends the check", async () => {
    const sent = serveUpdate();
    const held = deferred();
    server.use(
      http.get(`*/api/discoveries/${CHECK_ID}`, async () => {
        await held.promise;
        return HttpResponse.json(checkView());
      }),
    );
    const { router, user } = renderApp(link);
    await screen.findByRole("checkbox", { name: `Use ${LETTER.name} in this report` });
    expect(router.state.location.search).toContain("from="); // the check is not read yet
    expect(screen.getByRole("button", { name: "Write the report" })).toBeDisabled();
    held.resolve();
    expect(await line()).toHaveTextContent("This report updates an accepted one.");
    expect(router.state.location.search).not.toContain("from=");
    expect(router.state.location.search).toContain(`changes=${CHECK_ID}`);
    expect(chosen(router.state.location.search)).toEqual([PORT.id, LETTER.id]);
    expect(screen.getByRole("textbox", { name: "Value statement" })).toHaveValue(
      EARLIER.value_statement,
    );
    await user.click(screen.getByRole("button", { name: "Write the report" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({
      source_ids: [PORT.id, LETTER.id],
      change_check_id: CHECK_ID,
    });
  });

  it("moves the focus from the link to the line that says what the report updates", async () => {
    serveUpdate();
    const { user } = renderApp(`/new?project=${project.id}&check=${CHECK_ID}`);
    await user.click(await screen.findByRole("link", { name: "Start an update" }));
    await waitFor(async () => expect(await line()).toHaveFocus());
  });

  it("does not send the check once one of its sources is left out, and says so", async () => {
    const sent = serveUpdate();
    const { user } = renderApp(link);
    expect(await line()).toHaveTextContent("Its record will keep");
    await user.click(screen.getByRole("checkbox", { name: `Use ${LETTER.name} in this report` }));
    await waitFor(async () =>
      expect(await line()).toHaveTextContent("will not be kept with this report"),
    );
    await user.click(screen.getByRole("button", { name: "Write the report" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).not.toHaveProperty("change_check_id");
  });

  it("fills the form from the earlier report alone when the check cannot be read", async () => {
    const sent = serveUpdate();
    server.use(
      http.get(`*/api/discoveries/${CHECK_ID}`, () =>
        HttpResponse.json({ detail: "discovery not found" }, { status: 404 }),
      ),
    );
    const { router, user } = renderApp(link);
    expect(await screen.findByRole("alert")).toHaveTextContent("discovery not found");
    await waitFor(() => expect(router.state.location.search).not.toContain("from="));
    expect(chosen(router.state.location.search)).toEqual([PORT.id]);
    expect(screen.queryByRole("status", { name: "Update" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Write the report" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).not.toHaveProperty("change_check_id");
  });

  it("ignores a check of another project", async () => {
    serveUpdate(checkView({ project_id: "another" }));
    const { router } = renderApp(link);
    await waitFor(() => expect(router.state.location.search).not.toContain("from="));
    expect(chosen(router.state.location.search)).toEqual([PORT.id]);
    expect(screen.queryByRole("status", { name: "Update" })).toBeNull();
  });
});
