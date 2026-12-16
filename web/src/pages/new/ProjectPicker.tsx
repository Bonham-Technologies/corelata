import { useEffect, useId, useRef, useState } from "react";
import { ApiError } from "../../api/client";
import { useCreateProject, useProjects } from "../../api/projects";
import { useInfo } from "../../api/system";
import type { SystemInfo } from "../../api/types";
import { ErrorMessage, messageOf } from "../../components/ErrorMessage";
import { Loading } from "../../components/Loading";

type CallerGroups = NonNullable<SystemInfo["project_groups"]>;

/** New report without a project (M18 spec §5.1): choose one, or create one. */
export function ProjectPicker({
  projectId,
  onChange,
}: {
  projectId: string | null;
  /** `created` is true for a project just made here, so the page can move focus to it. */
  onChange: (projectId: string, created?: boolean) => void;
}) {
  const projects = useProjects();
  const create = useCreateProject();
  const info = useInfo();
  // project groups on (CRL-253): the caller's groups to offer; absent, the form is as before
  const offer = info.data?.project_groups ?? null;
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState("");
  const [chosen, setChosen] = useState<string[]>([]);
  const [added, setAdded] = useState<string[]>([]);
  // an admin's typed group not yet added: Create adds it, so it is never dropped (fails closed)
  const [another, setAnother] = useState("");
  const selectId = useId();
  const nameId = useId();
  // Any 422 to a request that named groups belongs to the group field: the API's group errors
  // do not all start with "groups:" (a name with the delimiter, too many groups).
  const sentGroups = (create.variables?.groups?.length ?? 0) > 0;
  const groupError =
    sentGroups && create.error instanceof ApiError && create.error.status === 422
      ? create.error
      : null;

  function clearGroups() {
    setChosen([]);
    setAdded([]);
    setAnother("");
  }

  /** The groups to send: those checked, and a typed group Add was not pressed for. */
  function groupsToSend(offered: string[]): string[] {
    const typed = another.trim();
    if (!typed) return [...chosen].sort();
    if (!offered.includes(typed) && !added.includes(typed)) setAdded([...added, typed]);
    const groups = chosen.includes(typed) ? chosen : [...chosen, typed];
    setChosen(groups);
    setAnother("");
    return [...groups].sort();
  }

  function cancel() {
    setCreating(false);
    create.reset();
    clearGroups();
  }

  function submit(event: React.FormEvent) {
    event.preventDefault();
    create.mutate(
      { name: name.trim(), groups: offer ? groupsToSend(offer.groups) : undefined },
      {
        onSuccess: (project) => {
          setCreating(false);
          setName("");
          create.reset();
          clearGroups();
          onChange(project.id, true);
        },
      },
    );
  }

  return (
    <section aria-label="Project" className="card">
      <h2>Which project is it for?</h2>
      {projects.isPending ? (
        <Loading what="Loading projects" />
      ) : (
        <div className="field">
          <label htmlFor={selectId}>Project</label>
          <div className="row">
            <select
              id={selectId}
              value={projectId ?? ""}
              onChange={(event) => onChange(event.target.value)}
            >
              <option value="">Choose a project…</option>
              {(projects.data ?? []).map((p) => (
                <option key={p.id} value={p.id} dir="auto">
                  {p.name}
                </option>
              ))}
            </select>
            {creating ? null : (
              <button type="button" onClick={() => setCreating(true)}>
                New project
              </button>
            )}
          </div>
        </div>
      )}
      {projects.error ? <ErrorMessage error={projects.error} /> : null}
      {creating ? (
        <form aria-label="New project" className="row" onSubmit={submit}>
          <label htmlFor={nameId} className="muted">
            Project name
          </label>
          <input
            id={nameId}
            value={name}
            maxLength={200}
            onChange={(event) => setName(event.target.value)}
            dir="auto"
          />
          {offer ? (
            <ProjectGroups
              offer={offer}
              chosen={chosen}
              added={added}
              another={another}
              onChoose={setChosen}
              onAdd={setAdded}
              onAnother={setAnother}
              error={groupError}
            />
          ) : null}
          <button
            type="submit"
            className="primary"
            disabled={!name.trim() || create.isPending || info.isPending}
          >
            Create
          </button>
          <button type="button" onClick={cancel}>
            Cancel
          </button>
        </form>
      ) : null}
      {create.error && !groupError ? <ErrorMessage error={create.error} /> : null}
    </section>
  );
}

/** Who can open the new project (CRL-253): the caller's own groups, and for an admin any group
 * they type. None chosen leaves it open to every signed-in user, as the API does. */
function ProjectGroups({
  offer,
  chosen,
  added,
  another,
  onChoose,
  onAdd,
  onAnother,
  error,
}: {
  offer: CallerGroups;
  chosen: string[];
  added: string[];
  /** The admin's typed group, kept by the form so that Create sends it too. */
  another: string;
  onChoose: (groups: string[]) => void;
  onAdd: (groups: string[]) => void;
  onAnother: (text: string) => void;
  error: ApiError | null;
}) {
  const anotherId = useId();
  const errorId = useId();
  const options = [...offer.groups, ...added];
  // A refused group: focus goes back into the field, to the first group chosen, so the message
  // (the fieldset's description) is read with it and the choice can be changed at once.
  const fieldset = useRef<HTMLFieldSetElement>(null);
  useEffect(() => {
    if (!error) return;
    const field = fieldset.current;
    const target =
      field?.querySelector<HTMLInputElement>("input[type=checkbox]:checked") ??
      field?.querySelector<HTMLInputElement>("input");
    target?.focus();
  }, [error]);

  function toggle(group: string, on: boolean) {
    onChoose(on ? [...chosen, group] : chosen.filter((g) => g !== group));
  }

  function addAnother() {
    const group = another.trim();
    if (!group) return;
    if (!options.includes(group)) onAdd([...added, group]);
    if (!chosen.includes(group)) onChoose([...chosen, group]);
    onAnother("");
  }

  return (
    <fieldset
      ref={fieldset}
      className="project-groups"
      aria-describedby={error ? errorId : undefined}
    >
      <legend>Who can open it</legend>
      {options.length === 0 && !offer.admin ? (
        <p className="muted">You are in no groups, so every signed-in user can open it.</p>
      ) : chosen.length === 0 ? (
        <p className="muted">None chosen: every signed-in user can open it.</p>
      ) : (
        <p className="muted">Only the groups checked, and admins, can open it.</p>
      )}
      {options.length > 0 ? (
        <ul className="group-list">
          {options.map((group) => (
            <li key={group}>
              <label className="row">
                <input
                  type="checkbox"
                  checked={chosen.includes(group)}
                  onChange={(event) => toggle(group, event.target.checked)}
                />
                <span dir="auto">{group}</span>
              </label>
            </li>
          ))}
        </ul>
      ) : null}
      {offer.admin ? (
        <div className="row">
          <label htmlFor={anotherId} className="muted">
            Another group
          </label>
          <input
            id={anotherId}
            value={another}
            maxLength={100}
            dir="auto"
            onChange={(event) => onAnother(event.target.value)}
            onKeyDown={(event) => {
              if (event.key !== "Enter") return;
              event.preventDefault(); // Enter here adds the group; it does not create the project
              addAnother();
            }}
          />
          <button type="button" disabled={!another.trim()} onClick={addAnother}>
            Add
          </button>
        </div>
      ) : null}
      {error ? (
        <p role="alert" id={errorId} className="error">
          {messageOf(error)}
        </p>
      ) : null}
    </fieldset>
  );
}
