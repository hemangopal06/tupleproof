import type { Cell } from "../types";

export function show(v: Cell): string {
  if (v === null) return "NULL";
  if (v === true) return "true";
  if (v === false) return "false";
  return v === "" ? "''" : String(v);
}

interface Props {
  caption?: string;
  columns: string[];
  rows: Cell[][];
  /** Rows the other query does not return. */
  alone?: number[];
}

export function Grid({ caption, columns, rows, alone = [] }: Props) {
  return (
    <div className="grid" tabIndex={0} role="group" aria-label={caption ?? "Result rows"}>
      <table>
        {caption && <caption>{caption}</caption>}
        <thead>
          <tr>
            {columns.map((c, i) => (
              <th key={i} scope="col">
                {c}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i} className={alone.includes(i) ? "alone" : undefined}>
              {row.map((v, j) => (
                <td key={j} className={v === null ? "null" : undefined}>
                  {show(v)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
