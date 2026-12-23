export type MarkState = "apart" | "same" | "wait";

/** Two rows, one per query. They sit exactly on top of each other when the answers match. */
export function Mark({ state = "apart" }: { state?: MarkState }) {
  return (
    <span className={`mark ${state}`} aria-hidden="true">
      <i />
      <i />
    </span>
  );
}
