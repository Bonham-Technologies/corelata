/** The Sources tab's upload notices (CRL-325), joined to the project's source list. */
import { act, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { projectKeys } from "../../api/projects";
import type { SourceSummary, SourceView } from "../../api/types";
import { project, RUN_ID, runTrace, sources } from "../../test/fixtures";
import { renderWithClient } from "../../test/render";
import { server } from "../../test/server";
import { SourcesTab } from "./SourcesTab";

/** Each source's part of the table: its own row and those under it. */
const sourceRows = (table: HTMLElement) => within(table).getAllByRole("rowgroup").slice(1);

const tables = {
  code: "tables_not_recognised" as const,
  count: 2,
  text: "2 tables were not recognised; their text was read as paragraphs",
};
const charset = {
  code: "charset_assumed" as const,
  count: 1,
  text: "the text does not say its character set; it was read as windows-1252",
};
const [plain, coglossa] = runTrace.summary.sources;
const url = `*/api/projects/${project.id}/sources`;

async function shownWith(listed: SourceView[], summaries: SourceSummary[] = [plain!, coglossa!]) {
  const trace = { ...runTrace, summary: { ...runTrace.summary, sources: summaries } };
  let asked = false;
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(trace)),
    http.get(url, () => {
      asked = true;
      return HttpResponse.json(listed);
    }),
  );
  const { queryClient } = renderWithClient(<SourcesTab runId={RUN_ID} projectId={project.id} />);
  const table = await screen.findByRole("table", { name: "Sources" });
  await waitFor(() => expect(asked && queryClient.isFetching() === 0).toBe(true));
  return sourceRows(table);
}

it("shows a source's notices in the project page's words, and none for a source without", async () => {
  const rows = await shownWith([
    { ...sources[0]!, notices: [tables, charset] },
    { ...sources[1]!, sha256: "c".repeat(64), notices: [] },
  ]);
  const row = within(rows[0]!).getByRole("row", { name: /^Upload notices/ });
  expect(within(row).getByText(tables.text)).toBeInTheDocument();
  expect(within(row).getByText(charset.text)).toBeInTheDocument();
  expect(rows[1]).not.toHaveTextContent("Upload notices");
  expect(screen.queryByRole("alert")).toBeNull();
});

it("shows nothing for a source since removed, or uploaded before notices were kept", async () => {
  const rows = await shownWith([{ ...sources[1]!, sha256: "c".repeat(64), notices: null }]);
  for (const row of rows) expect(row).not.toHaveTextContent("Upload notices");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText(/could not be loaded/)).toBeNull();
});

it("tells sources of one file apart by kind and name", async () => {
  const one = { ...plain!, name: "a.txt" };
  const rows = await shownWith(
    [
      { ...sources[0]!, kind: "coglossa_export", notices: [charset] },
      { ...sources[0]!, id: "s2", name: "b.txt", notices: [] },
      { ...sources[0]!, id: "s3", name: "a.txt", notices: [tables] },
    ],
    [one, { ...one, id: "src2", name: "b.txt" }],
  );
  expect(rows[0]).toHaveTextContent(tables.text);
  expect(rows[0]).not.toHaveTextContent(charset.text);
  expect(rows[1]).not.toHaveTextContent("Upload notices");
});

it("finds a file uploaded again under another name", async () => {
  const rows = await shownWith([{ ...sources[0]!, name: "port (1).txt", notices: [tables] }]);
  expect(rows[0]).toHaveTextContent(tables.text);
});

it("says so when the project's sources can't be read, and still lists the run's", async () => {
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(runTrace)),
    http.get(url, () => HttpResponse.json({ detail: "no" }, { status: 500 })),
  );
  renderWithClient(<SourcesTab runId={RUN_ID} projectId={project.id} />);
  expect(await screen.findByText(/upload could not be loaded/)).toBeInTheDocument();
  expect(sourceRows(screen.getByRole("table", { name: "Sources" }))).toHaveLength(2);
});

it("keeps the notices it has when a later refresh of the project's sources fails", async () => {
  let calls = 0;
  server.use(
    http.get(`*/api/runs/${RUN_ID}/trace`, () => HttpResponse.json(runTrace)),
    http.get(url, () =>
      ++calls === 1
        ? HttpResponse.json([{ ...sources[0]!, notices: [tables] }])
        : HttpResponse.json({ detail: "no" }, { status: 500 }),
    ),
  );
  const { queryClient } = renderWithClient(<SourcesTab runId={RUN_ID} projectId={project.id} />);
  expect(await screen.findByText(tables.text)).toBeInTheDocument();
  const queryKey = projectKeys.sources(project.id);
  await act(() => queryClient.refetchQueries({ queryKey }));
  await waitFor(() => expect(queryClient.getQueryState(queryKey)?.status).toBe("error"));
  expect(screen.getByText(tables.text)).toBeInTheDocument();
  expect(screen.queryByText(/could not be loaded/)).toBeNull();
});
