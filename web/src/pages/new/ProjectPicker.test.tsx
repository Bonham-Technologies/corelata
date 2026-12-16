import { act, screen, waitFor, within } from "@testing-library/react";
import type { UserEvent } from "@testing-library/user-event";
import { delay, http, HttpResponse } from "msw";
import { deferred } from "../../test/deferred";
import { info, noRuns, packs, project, source } from "../../test/fixtures";
import { renderApp } from "../../test/render";
import { server } from "../../test/server";

// The page mounts the run options, which read the packs.
beforeEach(() => server.use(http.get("*/api/packs", () => HttpResponse.json(packs))));

const other = { ...project, id: "99999999-9999-9999-9999-999999999999", name: "Baltic" };

/** Create waits for system/info (CRL-253): it says whether the project's groups are asked. */
async function clickCreate(user: UserEvent) {
  const create = screen.getByRole("button", { name: "Create" });
  await waitFor(() => expect(create).toBeEnabled());
  await user.click(create);
}

it("lists projects, selects one into the URL and creates a new one", async () => {
  let created = 0;
  server.use(
    http.get("*/api/projects", () => HttpResponse.json(created ? [project, other] : [project])),
    http.post("*/api/projects", async ({ request }) => {
      created += 1;
      expect(await request.json()).toEqual({ name: "Baltic" });
      return HttpResponse.json(other, { status: 201 });
    }),
    http.get("*/api/projects/*/sources", () => HttpResponse.json([])),
    http.get("*/api/runs", () => HttpResponse.json(noRuns)),
  );
  const { router, user } = renderApp("/new");
  const picker = await screen.findByRole("combobox", { name: "Project" });
  expect(picker).toHaveValue("");
  await user.selectOptions(picker, project.id);
  expect(router.state.location.search).toBe(`?project=${project.id}`);
  expect(await screen.findByRole("heading", { name: project.name })).toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: "+ New report" }));
  await user.click(await screen.findByRole("button", { name: "New project" }));
  await user.type(screen.getByRole("textbox", { name: "Project name" }), "Baltic");
  // project groups off (CRL-253): no group field, and the request is as it was
  expect(screen.queryByRole("group", { name: "Who can open it" })).not.toBeInTheDocument();
  await clickCreate(user);
  await waitFor(() => expect(router.state.location.search).toBe(`?project=${other.id}`));
  expect(await screen.findByRole("heading", { name: "Baltic" })).toBeInTheDocument();
});

it("shows a duplicate-name conflict inline", async () => {
  server.use(
    http.get("*/api/projects", () => HttpResponse.json([project])),
    http.post("*/api/projects", () =>
      HttpResponse.json({ detail: "a project named 'Black Sea' already exists" }, { status: 409 }),
    ),
  );
  const { user } = renderApp("/new");
  await user.click(await screen.findByRole("button", { name: "New project" }));
  await user.type(screen.getByRole("textbox", { name: "Project name" }), "Black Sea");
  await clickCreate(user);
  expect(await screen.findByRole("alert")).toHaveTextContent("already exists");
});

it("keeps the project from the URL on reload", async () => {
  server.use(
    http.get("*/api/projects", () => HttpResponse.json([project])),
    http.get(`*/api/projects/${project.id}/sources`, () => HttpResponse.json([])),
    http.get("*/api/runs", () => HttpResponse.json(noRuns)),
  );
  renderApp(`/new?project=${project.id}`);
  expect(await screen.findByRole("heading", { name: project.name })).toBeInTheDocument();
  expect(await screen.findByRole("region", { name: "Sources" })).toBeInTheDocument();
});

it("cancels the new-project form and leaves the URL without a project", async () => {
  server.use(http.get("*/api/projects", () => HttpResponse.json([project])));
  const { router, user } = renderApp("/new");
  await user.click(await screen.findByRole("button", { name: "New project" }));
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("textbox", { name: "Project name" })).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await user.selectOptions(screen.getByRole("combobox", { name: "Project" }), "");
  expect(router.state.location.search).toBe("");
});

it("shows a project-list failure inline", async () => {
  server.use(
    http.get("*/api/projects", () =>
      HttpResponse.json({ detail: "database offline" }, { status: 400 }),
    ),
  );
  renderApp("/new");
  // the sidebar shows it too (M18 spec §3.3)
  expect(await within(screen.getByRole("main")).findByRole("alert")).toHaveTextContent(
    "database offline",
  );
});

it("shows no project field while the list is loading", async () => {
  server.use(
    http.get("*/api/projects", async () => {
      await delay(50);
      return HttpResponse.json([project]);
    }),
  );
  renderApp("/new");
  expect(await screen.findByText("Loading projects…")).toBeInTheDocument();
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(await screen.findByRole("combobox", { name: "Project" })).toBeInTheDocument();
});

it("does not keep a stale create error after cancelling", async () => {
  server.use(
    http.get("*/api/projects", () => HttpResponse.json([project])),
    http.post("*/api/projects", () =>
      HttpResponse.json({ detail: "a project named 'X' already exists" }, { status: 409 }),
    ),
  );
  const { user } = renderApp("/new");
  await user.click(await screen.findByRole("button", { name: "New project" }));
  await user.type(screen.getByRole("textbox", { name: "Project name" }), "X");
  await clickCreate(user);
  expect(await screen.findByRole("alert")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("does not carry a source selection across browser navigation to another project", async () => {
  const other = { ...project, id: "99999999-9999-9999-9999-999999999999", name: "Baltic" };
  const sourcesB = [{ ...source, id: "88888888-8888-8888-8888-888888888888", name: "b.txt" }];
  server.use(
    http.get("*/api/projects", () => HttpResponse.json([project, other])),
    http.get(`*/api/projects/${project.id}/sources`, () => HttpResponse.json([source])),
    http.get(`*/api/projects/${other.id}/sources`, () => HttpResponse.json(sourcesB)),
    http.get("*/api/runs", () => HttpResponse.json(noRuns)),
  );
  const { router, user } = renderApp(`/new?project=${project.id}`);
  const box = await screen.findByRole("checkbox", { name: "Use port.txt in this report" });
  await user.click(box);
  expect(box).not.toBeChecked();
  await act(() => router.navigate(`/new?project=${other.id}`));
  expect(
    await screen.findByRole("checkbox", { name: "Use b.txt in this report", checked: true }),
  ).toBeChecked();
});

it("moves focus to the new project's heading after Create (M18 polish F1)", async () => {
  let created = false;
  server.use(
    http.get("*/api/projects", () => HttpResponse.json(created ? [project, other] : [project])),
    http.post("*/api/projects", () => {
      created = true;
      return HttpResponse.json(other, { status: 201 });
    }),
    http.get("*/api/projects/*/sources", () => HttpResponse.json([])),
    http.get("*/api/runs", () => HttpResponse.json(noRuns)),
  );
  const { user } = renderApp("/new");
  await user.click(await screen.findByRole("button", { name: "New project" }));
  await user.type(screen.getByRole("textbox", { name: "Project name" }), "Baltic");
  await clickCreate(user);
  const heading = await screen.findByRole("heading", { name: "Baltic" });
  await waitFor(() => expect(heading).toHaveFocus());
  expect(heading).toHaveAttribute("tabindex", "-1");
});

it("leaves focus alone when a project is chosen from the list", async () => {
  server.use(
    http.get("*/api/projects", () => HttpResponse.json([project])),
    http.get("*/api/projects/*/sources", () => HttpResponse.json([])),
    http.get("*/api/runs", () => HttpResponse.json(noRuns)),
  );
  const { user } = renderApp("/new");
  await user.selectOptions(await screen.findByRole("combobox", { name: "Project" }), project.id);
  const heading = await screen.findByRole("heading", { name: project.name });
  expect(heading).not.toHaveFocus();
});

describe("project groups (CRL-253)", () => {
  const groupsOn = (groups: string[], admin = false) =>
    server.use(
      http.get("*/api/system/info", () =>
        HttpResponse.json({ ...info, project_groups: { groups, admin } }),
      ),
    );

  /** Serves the list and records each POST body; answers 201 unless `refuse` is given. */
  function serveCreate(refuse?: { status: number; detail: string }) {
    const posted: unknown[] = [];
    server.use(
      http.get("*/api/projects", () => HttpResponse.json([project])),
      http.post("*/api/projects", async ({ request }) => {
        posted.push(await request.json());
        return refuse
          ? HttpResponse.json({ detail: refuse.detail }, { status: refuse.status })
          : HttpResponse.json(other, { status: 201 });
      }),
      http.get("*/api/projects/*/sources", () => HttpResponse.json([])),
      http.get("*/api/runs", () => HttpResponse.json(noRuns)),
    );
    return posted;
  }

  async function openForm(user: UserEvent, name = "Baltic") {
    await user.click(await screen.findByRole("button", { name: "New project" }));
    if (name) await user.type(screen.getByRole("textbox", { name: "Project name" }), name);
    return screen.findByRole("group", { name: "Who can open it" });
  }

  it("restricts a new project to the groups the analyst checks", async () => {
    groupsOn(["baltic-desk", "black-sea"]);
    const posted = serveCreate();
    const { router, user } = renderApp("/new");
    const group = await openForm(user);
    expect(within(group).getByText(/None chosen: every signed-in user can open it/)).toBeVisible();
    const box = within(group).getByRole("checkbox", { name: "baltic-desk" });
    expect(box).not.toBeChecked();
    expect(within(group).getByText("baltic-desk")).toHaveAttribute("dir", "auto");
    expect(within(group).queryByRole("textbox")).toBeNull(); // only admins type a group
    await user.click(box);
    // once a group is checked, the hint says who can open it
    expect(within(group).queryByText(/None chosen/)).toBeNull();
    expect(
      within(group).getByText("Only the groups checked, and admins, can open it."),
    ).toBeVisible();
    await clickCreate(user);
    await waitFor(() => expect(router.state.location.search).toBe(`?project=${other.id}`));
    expect(posted).toEqual([{ name: "Baltic", groups: ["baltic-desk"] }]);
  });

  it("sends no groups when none is checked", async () => {
    groupsOn(["baltic-desk"]);
    const posted = serveCreate();
    const { router, user } = renderApp("/new");
    const group = await openForm(user);
    await user.click(within(group).getByRole("checkbox", { name: "baltic-desk" }));
    await user.click(within(group).getByRole("checkbox", { name: "baltic-desk" }));
    await clickCreate(user);
    await waitFor(() => expect(router.state.location.search).toBe(`?project=${other.id}`));
    expect(posted).toEqual([{ name: "Baltic" }]);
  });

  it("tells a caller in no groups that the project is open to everyone", async () => {
    groupsOn([]);
    serveCreate();
    const { user } = renderApp("/new");
    const group = await openForm(user);
    expect(within(group).queryByRole("checkbox")).toBeNull();
    expect(group).toHaveTextContent(/You are in no groups/);
  });

  it.each([
    "groups: you are not in baltic-desk",
    "group 'a,b' contains the delimiter ',' (auth.groups_delimiter)",
  ])("shows a 422 on the groups in the group field: %s", async (detail) => {
    groupsOn(["alpha-desk", "baltic-desk"]);
    serveCreate({ status: 422, detail });
    const { user } = renderApp("/new");
    const group = await openForm(user);
    await user.click(within(group).getByRole("checkbox", { name: "baltic-desk" }));
    await clickCreate(user);
    const alert = await within(group).findByRole("alert");
    expect(alert).toHaveTextContent(detail);
    expect(screen.getAllByRole("alert")).toEqual([alert]);
    expect(group).toHaveAttribute("aria-describedby", alert.id);
    // focus goes back to the group chosen, which the message describes
    expect(within(group).getByRole("checkbox", { name: "baltic-desk" })).toHaveFocus();
    // Cancel clears the choice and the message
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alert")).toBeNull();
    const again = await openForm(user, "");
    expect(within(again).getByRole("checkbox", { name: "baltic-desk" })).not.toBeChecked();
    expect(again).not.toHaveAttribute("aria-describedby");
  });

  it("keeps a 422 without groups, and a 409 with them, on the general line", async () => {
    groupsOn(["baltic-desk"]);
    serveCreate({ status: 409, detail: "a project named 'Baltic' already exists" });
    const { user } = renderApp("/new");
    const group = await openForm(user);
    await user.click(within(group).getByRole("checkbox", { name: "baltic-desk" }));
    await clickCreate(user);
    expect(await screen.findByRole("alert")).toHaveTextContent("already exists");
    expect(within(group).queryByRole("alert")).toBeNull();
    serveCreate({ status: 422, detail: "name: too long" });
    await user.click(within(group).getByRole("checkbox", { name: "baltic-desk" }));
    await clickCreate(user);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("name: too long"));
    expect(within(group).queryByRole("alert")).toBeNull();
  });

  it("lets an admin add any group, and clears the choice after a success", async () => {
    groupsOn(["ops"], true);
    const posted = serveCreate();
    const { router, user } = renderApp("/new");
    const group = await openForm(user);
    const another = within(group).getByRole("textbox", { name: "Another group" });
    expect(another).toHaveAttribute("maxLength", "100");
    const add = within(group).getByRole("button", { name: "Add" });
    expect(add).toBeDisabled();
    await user.type(another, "   ");
    expect(add).toBeDisabled();
    await user.type(another, "{Enter}"); // nothing to add, and no Create either
    expect(within(group).getAllByRole("checkbox")).toHaveLength(1);
    await user.clear(another);
    await user.type(another, " kyiv-desk ");
    await user.click(add);
    expect(another).toHaveValue("");
    const added = within(group).getByRole("checkbox", { name: "kyiv-desk" });
    expect(added).toBeChecked();
    // adding a group already offered checks it rather than listing it twice
    await user.type(another, "ops{Enter}");
    expect(within(group).getAllByRole("checkbox", { name: "ops" })).toHaveLength(1);
    expect(within(group).getByRole("checkbox", { name: "ops" })).toBeChecked();
    expect(router.state.location.search).toBe(""); // Enter in the group box adds, not creates
    await clickCreate(user);
    await waitFor(() => expect(router.state.location.search).toBe(`?project=${other.id}`));
    expect(posted).toEqual([{ name: "Baltic", groups: ["kyiv-desk", "ops"] }]);
    await user.click(screen.getByRole("link", { name: "+ New report" }));
    const again = await openForm(user, "");
    expect(within(again).queryByRole("checkbox", { name: "kyiv-desk" })).toBeNull();
    expect(within(again).getByRole("checkbox", { name: "ops" })).not.toBeChecked();
  });

  it("sends an admin's typed group with Create even without Add (fails closed)", async () => {
    groupsOn(["ops"], true);
    const posted = serveCreate({ status: 422, detail: "groups: kept for a second try" });
    const { user } = renderApp("/new");
    const group = await openForm(user);
    const another = within(group).getByRole("textbox", { name: "Another group" });
    await user.type(another, " kyiv-desk ");
    await clickCreate(user);
    await within(group).findByRole("alert");
    expect(posted).toEqual([{ name: "Baltic", groups: ["kyiv-desk"] }]);
    // the typed group is now listed and checked, so the second try sends it again
    expect(another).toHaveValue("");
    expect(within(group).getByRole("checkbox", { name: "kyiv-desk" })).toBeChecked();
    // a typed group that is offered and already checked is sent once
    await user.click(within(group).getByRole("checkbox", { name: "ops" }));
    await user.type(another, "ops");
    await clickCreate(user);
    await waitFor(() => expect(posted).toHaveLength(2));
    expect(posted[1]).toEqual({ name: "Baltic", groups: ["kyiv-desk", "ops"] });
    expect(within(group).getAllByRole("checkbox", { name: "ops" })).toHaveLength(1);
  });

  it("waits for system/info before Create", async () => {
    const gate = deferred();
    server.use(
      http.get("*/api/system/info", async () => {
        await gate.promise;
        return HttpResponse.json({ ...info, project_groups: { groups: ["red"], admin: false } });
      }),
    );
    serveCreate();
    const { user } = renderApp("/new");
    await user.click(await screen.findByRole("button", { name: "New project" }));
    await user.type(screen.getByRole("textbox", { name: "Project name" }), "Baltic");
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    gate.resolve();
    expect(await screen.findByRole("group", { name: "Who can open it" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
  });

  it("creates as before when system/info fails", async () => {
    server.use(
      http.get("*/api/system/info", () => HttpResponse.json({ detail: "down" }, { status: 500 })),
    );
    const posted = serveCreate();
    const { router, user } = renderApp("/new");
    await user.click(await screen.findByRole("button", { name: "New project" }));
    await user.type(screen.getByRole("textbox", { name: "Project name" }), "Baltic");
    await clickCreate(user);
    await waitFor(() => expect(router.state.location.search).toBe(`?project=${other.id}`));
    expect(posted).toEqual([{ name: "Baltic" }]);
    expect(screen.queryByRole("group", { name: "Who can open it" })).toBeNull();
  });
});
