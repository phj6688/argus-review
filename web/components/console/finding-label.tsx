"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, useTransition } from "react";
import { CheckIcon, MinusIcon } from "@/components/ui/icons";
import { setFindingMark } from "@/lib/api";
import { isGitLabKey } from "@/lib/forge";
import type { FindingMark, MarkValue, VerifiedFinding } from "@/lib/types";

const COPY = {
  real: "Real bug",
  fp: "False positive",
  undo: "Undo",
  saving: "Saving",
  // A timeout can hide a save that did reach the database.
  saveError: "Argus did not confirm the label. Try again, or reload the page to see what is stored.",
  state: {
    real: "Labelled a real bug",
    fp: "Labelled a false positive",
    stale: "Labelled outdated",
    cant_locate: "Labelled not found in the code",
    unsure: "Labelled unsure",
  } satisfies Record<MarkValue, string>,
  machine: (mark: MarkValue) => `Automatic label: ${COPY.machineName[mark]}.`,
  machineName: {
    real: "real bug",
    fp: "false positive",
    stale: "outdated",
    cant_locate: "not found in the code",
    unsure: "unsure",
  } satisfies Record<MarkValue, string>,
  notPosted: (gitlab: boolean) => `A label stays in Argus. Nothing is posted to the ${gitlab ? "MR" : "PR"}.`,
  suppressed: "Later AI reviews leave out the same title in this file.",
  noRepo: "This review names no repository, so later reviews can report it again.",
  stillChecked: "This comes from a fixed check, so later reviews can report it again.",
};

const BUTTON =
  "inline-flex min-h-[44px] items-center rounded-[8px] border px-[14px] text-[12.5px] font-medium transition-colors disabled:cursor-wait disabled:opacity-60";

/** The operator's label on one finding. It changes only after the API stored it. */
export function FindingLabel({ vf, repo }: { vf: VerifiedFinding; repo: string }) {
  const router = useRouter();
  const [mark, setMark] = useState<FindingMark | null>(vf.mark ?? null);
  // A refresh can bring a label this card did not set, such as the automatic one
  // under a label that was just taken back.
  const stored = `${vf.mark?.source}:${vf.mark?.mark}`;
  const [seen, setSeen] = useState(stored);
  if (seen !== stored) {
    setSeen(stored);
    setMark(vf.mark ?? null);
  }
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const [, startRefresh] = useTransition();
  const bar = useRef<HTMLDivElement>(null);
  const moveFocus = useRef(false);
  const label = mark?.source === "operator" ? mark.mark : null;

  // The pressed button leaves the page with the old state, so a keyboard user
  // would fall back to the top of the document.
  useEffect(() => {
    if (!moveFocus.current) return;
    moveFocus.current = false;
    bar.current?.querySelector("button")?.focus();
  }, [label]);

  async function save(next: "real" | "fp" | null) {
    setSaving(true);
    setFailed(false);
    try {
      await setFindingMark(vf.id, next);
      moveFocus.current = true;
      // Under a label that is taken back, an automatic one shows again.
      const machine = vf.mark?.source === "machine" ? vf.mark : null;
      setMark(next ? { mark: next, source: "operator" } : machine);
      // The router keeps the old page for the back button; drop it.
      startRefresh(() => router.refresh());
    } catch {
      setFailed(true);
    } finally {
      setSaving(false);
    }
  }

  const fixedCheck = vf.lane != null && vf.lane !== "llm";
  const later = fixedCheck ? COPY.stillChecked : repo ? COPY.suppressed : COPY.noRepo;
  const note = label === "fp" ? later : COPY.notPosted(isGitLabKey(repo));

  return (
    <div
      ref={bar}
      data-testid="finding-label"
      aria-busy={saving}
      className="flex flex-wrap items-center gap-x-[10px] gap-y-2 border-t border-[var(--line-06)] px-5 py-3"
    >
      {!label && (
        <>
          <button
            type="button"
            disabled={saving}
            onClick={() => save("real")}
            className={BUTTON}
            style={{ borderColor: "var(--sage-35)", background: "var(--sage-08)", color: "var(--color-sage)" }}
          >
            {COPY.real}
          </button>
          <button
            type="button"
            disabled={saving}
            onClick={() => save("fp")}
            className={`${BUTTON} border-[var(--line-14)] bg-transparent text-dim hover:text-text`}
          >
            {COPY.fp}
          </button>
        </>
      )}
      <div role="status" className={`flex min-w-0 flex-wrap items-center gap-x-2 text-[12.5px] leading-[1.55] text-dim ${label ? "flex-1" : ""}`}>
        {label && (
          <span
            className="inline-flex items-center gap-[7px] font-medium"
            style={{ color: label === "real" ? "var(--color-sage)" : "var(--color-text)" }}
          >
            {label === "real" ? <CheckIcon /> : <MinusIcon />} {COPY.state[label]}.
          </span>
        )}
        <span>{saving ? COPY.saving : `${!label && mark ? `${COPY.machine(mark.mark)} ` : ""}${note}`}</span>
      </div>
      {label && (
        <button
          type="button"
          disabled={saving}
          onClick={() => save(null)}
          className={`${BUTTON} ml-auto border-[var(--line-14)] bg-transparent text-dim hover:text-text`}
        >
          {COPY.undo}
        </button>
      )}
      {failed && (
        <p role="alert" className="w-full text-[12.5px]" style={{ color: "var(--color-critical)" }}>
          {COPY.saveError}
        </p>
      )}
    </div>
  );
}
