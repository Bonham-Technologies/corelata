import { useEffect, useId, useRef, useState } from "react";
import { useNavigate } from "react-router";
import { exportUrl, reportUrl } from "../../api/client";
import { rerunFreed, useReview, useReviewMarks } from "../../api/runs";
import type { ReviewMarks, ReviewState } from "../../api/types";
import { CharCount, nearLimit } from "../../components/CharCount";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import { ErrorMessage } from "../../components/ErrorMessage";
import { Menu } from "../../components/Menu";
import { NOTE_MAX_LENGTH } from "../../lib/limits";
import { plural } from "../../lib/words";

/** "2 of 5 claims checked" (CRL-139): what the reviewer checked, shown before Accept. */
export function checkedText(marks: ReviewMarks): string {
  return `${marks.checked} of ${plural(marks.claims, "claim")} checked`;
}

/** The key-judgment claims not yet checked, when the team's profile requires them all checked
 * before Accept (CRL-139). */
export function stillToCheck(marks: ReviewMarks): string[] {
  const checked = new Set(marks.marks.filter((m) => m.mark === "checked").map((m) => m.claim_id));
  return marks.key_judgment_claim_ids.filter((id) => !checked.has(id));
}

/** The claims marked disputed, in the order the marks list them (CRL-158). */
export function disputedClaims(marks: ReviewMarks): string[] {
  return marks.marks.filter((m) => m.mark === "disputed").map((m) => m.claim_id);
}

/** Whether the team's profile will refuse an Accept now (CRL-158): it requires every key-judgment
 * claim checked and none disputed, and one is not. The server checks the same (CRL-139). */
export function acceptBlocked(marks: ReviewMarks | undefined): boolean {
  return Boolean(
    marks?.require_key_judgments_checked &&
    (stillToCheck(marks).length > 0 || disputedClaims(marks).length > 0),
  );
}

/** The Download menu's items (M18 spec §5.4): the report's formats and the trace, with plain
 * names, the PDF among them (CRL-172), and for a checked report its standards sheet (CRL-94). */
export function downloads(
  runId: string,
  checked = false,
  exportError: string | null = null,
): Download[] {
  return [
    {
      name: "Word document (DOCX)",
      href: reportUrl(runId, "docx", { download: true }),
      failure: exportFailure(exportError, "DOCX"),
    },
    {
      name: "PDF (accessible, archival)",
      href: reportUrl(runId, "pdf", { download: true }),
      failure: exportFailure(exportError, "PDF"),
    },
    { name: "Markdown", href: reportUrl(runId, "md", { download: true }), failure: null },
    { name: "Web page (HTML)", href: reportUrl(runId, "html", { download: true }), failure: null },
    ...(checked
      ? [{ name: "Standards sheet (CSV)", href: exportUrl(runId, "findings.csv"), failure: null }]
      : []),
    { name: "Trace (JSON)", href: exportUrl(runId, "trace.json"), failure: null },
  ];
}

/** One Download menu item; `failure` is the run's "<FORMAT> export failed: …" line when that
 * format's export failed (CRL-230), so the menu does not offer a file the server answers 409 for. */
export type Download = { name: string; href: string; failure: string | null };

/** The line of a run's `export_error` that says `format`'s export failed (the server's
 * `format_failure`, CRL-172), or null. */
function exportFailure(exportError: string | null, format: "DOCX" | "PDF"): string | null {
  const prefix = `${format} export failed`;
  return exportError?.split(LINE_BREAK).find((line) => line.startsWith(prefix)) ?? null;
}

/** The line boundaries Python's `str.splitlines` splits on, which `format_failure` uses, so the
 * menu and the server agree on which format failed. */
// eslint-disable-next-line no-control-regex -- \x1c-\x1e are among splitlines' boundaries
const LINE_BREAK = /\r\n|[\n\v\f\r\x1c-\x1e\x85\u2028\u2029]/;

/** The review header's actions (M18 spec §5.4): Accept, Return with note…, Download ▾. The
 * button rules are M9–M16's: both off while a request is out or once decided, on again when the
 * revision a return made ended without a report (R-M15-4), the note offered again then. */
export function ReviewActions({
  runId,
  review,
  onAccepted,
  checked = false,
  exportError = null,
}: {
  runId: string;
  review: ReviewState | null;
  /** The run's `export_error`: a format named in it is listed as unavailable, with the reason
   * (CRL-230). */
  exportError?: string | null;
  /** A finished report written elsewhere and checked as it is (CRL-94): nothing to accept or
   * return, so only Download shows. */
  checked?: boolean;
  /** Called once the server has taken an Accept, so the page can move focus to its banner. */
  onAccepted?: () => void;
}) {
  const send = useReview(runId);
  const marks = useReviewMarks(runId, !checked).data;
  const disputed = marks?.disputed ?? 0;
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const acceptedHere = useRef(false);
  const [note, setNote] = useState("");
  const noteId = useId();
  const countId = useId();
  const whyId = useId();
  const exportId = useId();
  const blocked = acceptBlocked(marks);
  const busy = send.isPending;
  const freed = rerunFreed(review); // R-M15-4: Return and Accept are offered again
  const decided = review !== null && !freed;

  /** Accept is final (CRL-127), so the button only asks; this sends it once confirmed. On success
   * the dialog closes, and only then does the page move focus to the banner: while a modal dialog
   * is open the page behind it is inert and cannot take focus. */
  function accept() {
    send.mutate(
      { action: "accept", note: "" },
      {
        onSuccess: () => {
          acceptedHere.current = true;
          setConfirming(false);
        },
      },
    );
  }

  // The dialog is a child, so its effect (which closes it) has run by the time this one does.
  useEffect(() => {
    if (confirming || !acceptedHere.current) return;
    acceptedHere.current = false;
    onAccepted?.();
  });

  function sendReturn() {
    send.mutate(
      { action: "return", note: note.trim() },
      {
        onSuccess: (result) => {
          setOpen(false);
          setNote("");
          if (result.child) navigate(`/runs/${result.child.run_id}`);
        },
      },
    );
  }

  return (
    <div className="row review-actions">
      {checked ? null : (
        <>
          <button
            type="button"
            className="primary"
            onClick={() => {
              send.reset();
              setConfirming(true);
            }}
            disabled={busy || decided}
          >
            Accept
          </button>
          <button
            type="button"
            onClick={() => {
              send.reset();
              if (freed && !note) setNote(review?.note ?? "");
              setOpen(true);
            }}
            disabled={busy || decided}
          >
            Return with note…
          </button>
          {marks ? <span className="muted">{checkedText(marks)}</span> : null}
        </>
      )}
      <Menu label="Download" button="Download ▾">
        {(close) =>
          downloads(runId, checked, exportError).map(({ name, href, failure }, i) =>
            failure ? (
              // a menu owns only items and groups (WAI-ARIA), so the reason sits in a group
              // with its item; the item stays focusable, and pressing it does nothing
              <div key={href} role="group" className="menu-group">
                <button
                  type="button"
                  role="menuitem"
                  aria-disabled="true"
                  aria-describedby={`${exportId}-${i}`}
                >
                  {name}
                </button>
                <p className="menu-note" id={`${exportId}-${i}`}>
                  {failure}
                </p>
              </div>
            ) : (
              <a key={href} role="menuitem" href={href} onClick={close}>
                {name}
              </a>
            ),
          )
        }
      </Menu>
      {send.error && !open && !confirming ? <ErrorMessage error={send.error} /> : null}
      <ConfirmDialog
        open={confirming}
        title="Accept this report?"
        confirmLabel="Accept report"
        busyLabel="Accepting…"
        cancelLabel="Cancel"
        busy={busy}
        confirmDisabled={decided || blocked}
        confirmDescribedBy={blocked ? whyId : undefined}
        onConfirm={accept}
        onCancel={() => {
          send.reset();
          setConfirming(false);
        }}
      >
        {confirming && send.error ? <ErrorMessage error={send.error} /> : null}
        <p>
          This is final. The report can't be returned afterwards, and it will be used as project
          memory.
        </p>
        {marks ? (
          <p>
            {checkedText(marks)}
            {disputed ? `, ${disputed} disputed` : ""}.
          </p>
        ) : null}
        {marks?.require_key_judgments_checked ? (
          <p className="muted" id={whyId}>
            Your team checks every claim a key judgment rests on, and leaves none disputed, before
            accepting.
            {stillToCheck(marks).length
              ? ` Still to check: ${stillToCheck(marks).join(", ")}.`
              : ""}
            {disputedClaims(marks).length ? ` Disputed: ${disputedClaims(marks).join(", ")}.` : ""}
            {blocked ? " Accept report stays off until then." : ""}
          </p>
        ) : null}
      </ConfirmDialog>
      <ConfirmDialog
        open={open}
        title="Return the report to the writer"
        confirmLabel="Return"
        busyLabel="Returning…"
        cancelLabel="Cancel"
        busy={busy}
        confirmDisabled={!note.trim() && disputed === 0}
        initialFocusId={noteId}
        onConfirm={sendReturn}
        onCancel={() => {
          send.reset();
          setOpen(false);
        }}
      >
        {send.error ? <ErrorMessage error={send.error} /> : null}
        <p className="muted">The note becomes guidance for the revised report.</p>
        {disputed ? (
          <p className="muted">
            {plural(disputed, "disputed claim")} {disputed === 1 ? "goes" : "go"} to the writer with
            your comments.
          </p>
        ) : null}
        {note.trim() || disputed ? null : <p className="muted">A note is required.</p>}
        <div className="field">
          <label htmlFor={noteId}>Note for the writer</label>
          <textarea
            id={noteId}
            rows={4}
            value={note}
            dir="auto"
            maxLength={NOTE_MAX_LENGTH}
            aria-describedby={nearLimit(note, NOTE_MAX_LENGTH) ? countId : undefined}
            onChange={(e) => setNote(e.target.value)}
          />
          <CharCount id={countId} value={note} max={NOTE_MAX_LENGTH} />
        </div>
      </ConfirmDialog>
    </div>
  );
}
