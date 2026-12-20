# CRL-214 follow-ups: project groups

A project may be restricted to groups the sign-in proxy names in `auth.groups_header`, so several
teams can share one Corelata stack with need-to-know between them. Nothing stores users or
passwords: the groups come from the proxy's header on every request. Spec: §10.1, the CRL-214
amendment, and §15 "User management", which the owner's approval of 2026-12-10 narrowed.

## Rulings

- **R-CRL214-1 (404, the unknown id's text).** A caller who cannot read a project gets, from every
  route that names it or its sources, runs, reports, traces, claims, marks, events or discoveries,
  the 404 an unknown id gets, with the same text (`project <id> not found`, `run <id> not found`,
  `discovery <id> not found`), raised from one line for both, before anything else the route
  checks: its body, query, the Coglossa setting, an upload's statement. A 403 would confirm that
  the id exists. With groups on, `PATCH /projects/{id}/sources/{sid}` answers
  `source <sid> not in project <id>` for an unknown source and another project's alike (the
  answer `POST /runs` and `POST /discoveries` already gave both); off, its two answers stay.
- **R-CRL214-2 (no header, no groups).** A missing or empty groups header means the caller is in
  no group and reads only open projects; it is not a 401, because a proxy sends no header for a
  signed-in user in no group. A header line that is not UTF-8 is ignored whole, so it opens
  nothing. A caller may be in any number of groups, of any length.
- **R-CRL214-3 (exact names).** Group names are matched exactly, case and inner spaces included,
  as identity providers send them; only spaces and tabs at either end are stripped, on both
  sides. `Red` does not open `red`.
- **R-CRL214-4 (who sets groups).** `POST /projects` takes `groups`; a caller who is not an admin
  may name only groups they are in, so nobody creates a project they cannot open; an admin names
  any. With `auth.groups_header` unset, `groups` (other than null or left out) is a 422: before
  CRL-214 an extra `groups` key was ignored and the project created, but storing groups nothing
  enforces would mislead. There is no API route to change groups afterwards: the operator uses
  `corelata project-groups`, which is never filtered and warns while the setting is unset. A
  project names at most 50 groups of at most 100 characters, with no control character and not
  the delimiter.
- **R-CRL214-5 (event streams).** `GET /runs/{id}/events` checks the caller when the stream opens.
  An open stream outlives a group change until the browser reconnects (every `retry` or network
  drop), and then answers 404.
- **R-CRL214-6 (project names stay unique).** Project names are unique across all projects, so
  creating a project with a name a hidden project holds answers 409 and so reveals that the name
  is taken. Removing that means changing the unique constraint, which is not an add-only
  migration and is the owner's decision. Criterion 3 covers routes that address a project, not
  name creation; this leak needs a guessed name.
- **R-CRL214-7 (fail closed on stored data).** A stored `groups` value that is not a list of
  non-empty strings (a hand-edited row, say) is read by admins alone: never as open, and a string
  is never read as its letters. NULL and `[]` are open. Enforcement keys on
  `auth.groups_header` being set, and on nothing else.
- **R-CRL214-8 (the run's config snapshot).** `auth.groups_header`, `groups_delimiter` and
  `admin_groups` are left out of a config's dump at their defaults, so `config_snapshot` and
  `config_hash` are unchanged until they are set; once set, they appear in each new run's
  `config_snapshot`, which anyone who can read that run's trace can read. `auth` stays outside
  `config_hash`.
- **R-CRL214-9 (another project's run on `POST /runs`).** A `parent_run_id` or
  `derived_from_run_id` of a project the caller cannot read answers 404, as an unknown run does,
  where it answered 422 "belongs to another project"; a readable run of another project keeps
  the 422. This happens only with groups on.
- **R-CRL214-10 (off is as before).** With `auth.groups_header` unset, no route reads the groups
  header or looks an id up for access: no extra statement, and an unknown id with an invalid body
  keeps its 422 (`api/tests/test_project_access.py` pins the answers, checked against main before
  the change). The OpenAPI document lists a route's dependency parameters after its own, so the
  order of `project_id`, `run_id` and the other path and query parameters changed in
  `schema/openapi.json`; names, types and requests are unchanged.
- **R-CRL214-11 (the access audit).** A request refused for want of a group is recorded by the
  access audit (CRL-216) with outcome `not_found` and, for a run or discovery, the project it
  belongs to: the operator's log names what was asked for; the caller's answer does not.
- **R-CRL214-12 (project memory and earlier runs).** Project memory (CRL-97) reads only the
  accepted reports of the run's own project, and a run can only be created in a project the
  caller reads, so it never crosses a project boundary. "Start from an earlier run" reads
  `GET /runs/{from}`, a 404 for a run the caller cannot read.

## Should fix soon

- ~~The operator guide's text for criterion 7 (nginx and oauth2-proxy examples, the proxy
  overwriting both headers, `project-groups`, the limits above) goes in a separate docs PR, which
  also regenerates the published site's copy; the ticket is not done until it merges.~~ — CRL-287:
  section 6, "Project groups" (not published on the site, so its copy is unchanged); the
  Troubleshooting row waits for a docs PR the owner merges, since that section is published.
- ~~Projects created in the web app are open to everyone until the operator runs
  `corelata project-groups`: the web app has no group picker.~~ — CRL-253: the New project form
  offers the caller's groups (`system/info` `project_groups`), and an admin may type any group.
- R-CRL214-6: the 409 on a name a hidden project holds; an owner's decision. — CRL-254

## Later

- CRL-253: the web app reads the caller's groups once per page load (`system/info`,
  `staleTime: Infinity`), so a change in membership shows in the group picker only after a
  reload. Cosmetic: the API still refuses a group the caller is no longer in.
- CRL-253: the picker offers at most 200 of the caller's groups (sorted; names a project cannot
  take are left out first). A member of more can still name the others through the API or ask an
  admin, who may type any group.

- A project whose stored groups are unreadable (R-CRL214-7) shows no `groups` in `ProjectView`
  to the admins who can read it; `corelata project-groups` names it.
- Read-versus-write permissions, stored users, roles and per-user grants stay out of scope (§15).
