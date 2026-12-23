import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { SQLDialect, sql } from "@codemirror/lang-sql";
import { HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { Annotation, Compartment, EditorState } from "@codemirror/state";
import { EditorView, keymap } from "@codemirror/view";
import { tags } from "@lezer/highlight";
import { useEffect, useRef } from "react";

const highlight = HighlightStyle.define([
  { tag: tags.keyword, class: "tok-word" },
  { tag: [tags.typeName, tags.bool, tags.null], class: "tok-word" },
  { tag: tags.string, class: "tok-text" },
  { tag: tags.number, class: "tok-number" },
  { tag: tags.comment, class: "tok-note" },
]);

// The stock dialects also mark words like "id", "name" and "day", which are column names far more often.
const WORDS =
  "all and any as asc between by case cast check constraint create cross current_date current_timestamp default " +
  "desc distinct else end except exists extract fetch filter first following for foreign from full group having in " +
  "inner intersect interval is join key last lateral left like ilike limit natural not nulls null offset on or order " +
  "outer over partition preceding primary qualify range references right row rows select set some table then to true " +
  "false unbounded union unique using values when where window with current only next";
const TYPES =
  "bigint boolean char date datetime decimal double enum float int integer numeric precision real serial smallint " +
  "text time timestamp timestamptz varchar";
const spec = { keywords: WORDS, types: TYPES };
const PLAIN = SQLDialect.define(spec);
const BACKTICKS = SQLDialect.define({ ...spec, identifierQuotes: "`", doubleQuotedStrings: true });

function grammar(dialect: string): SQLDialect {
  return dialect === "mysql" || dialect === "bigquery" ? BACKTICKS : PLAIN;
}

/** Marks a change that came from the page, so that it is not reported back as typing. */
const FromPage = Annotation.define<boolean>();

interface Props {
  id: string;
  label: string;
  value: string;
  dialect?: string;
  onChange?: (value: string) => void;
  onSubmit?: () => void;
}

/** A small SQL editor. Read-only when no `onChange` is given. */
export function SqlEditor({ id, label, value, dialect = "postgres", onChange, onSubmit }: Props) {
  const host = useRef<HTMLDivElement>(null);
  const view = useRef<EditorView | null>(null);
  const language = useRef(new Compartment());
  const handlers = useRef({ onChange, onSubmit });
  useEffect(() => {
    handlers.current = { onChange, onSubmit };
  });
  const editable = onChange !== undefined;

  useEffect(() => {
    if (!host.current) return;
    const editor = new EditorView({
      parent: host.current,
      state: EditorState.create({
        doc: value,
        extensions: [
          history(),
          keymap.of([
            {
              key: "Mod-Enter",
              run: () => {
                handlers.current.onSubmit?.();
                return true;
              },
            },
            ...defaultKeymap,
            ...historyKeymap,
          ]),
          language.current.of(sql({ dialect: grammar(dialect) })),
          syntaxHighlighting(highlight),
          EditorView.contentAttributes.of({ id, "aria-label": label }),
          EditorState.readOnly.of(!editable),
          EditorView.editable.of(editable),
          EditorView.lineWrapping,
          EditorView.updateListener.of((u) => {
            const typed = u.docChanged && !u.transactions.some((t) => t.annotation(FromPage));
            if (typed) handlers.current.onChange?.(u.state.doc.toString());
          }),
        ],
      }),
    });
    view.current = editor;
    return () => {
      editor.destroy();
      view.current = null;
    };
    // The editor is created once. Later changes to value and dialect are applied below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, label, editable]);

  useEffect(() => {
    const editor = view.current;
    if (editor && editor.state.doc.toString() !== value) {
      editor.dispatch({
        changes: { from: 0, to: editor.state.doc.length, insert: value },
        annotations: FromPage.of(true),
      });
    }
  }, [value]);

  useEffect(() => {
    view.current?.dispatch({
      effects: language.current.reconfigure(sql({ dialect: grammar(dialect) })),
    });
  }, [dialect]);

  return <div className="editor" ref={host} />;
}
