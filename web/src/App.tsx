import { useEffect, useState } from "react";
import { Mark } from "./components/Mark";
import { browserEngine } from "./engine/browser";
import { serverEngine, serverIsThere } from "./engine/server";
import type { Engine } from "./types";
import { CheckView } from "./views/CheckView";
import { HowView } from "./views/HowView";
import { QuizView } from "./views/QuizView";

const VIEWS = [
  ["check", "Check a rewrite"],
  ["quiz", "Quiz"],
  ["how", "How it works"],
] as const;
type View = (typeof VIEWS)[number][0];

function viewFromHash(): View {
  const name = window.location.hash.slice(1);
  return VIEWS.find(([v]) => v === name)?.[0] ?? "check";
}

export function App() {
  const [view, setView] = useState<View>(viewFromHash);
  const [engine, setEngine] = useState<Engine | null>(null);

  useEffect(() => {
    const follow = () => {
      setView(viewFromHash());
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", follow);
    return () => window.removeEventListener("hashchange", follow);
  }, []);

  useEffect(() => {
    let mounted = true;
    void serverIsThere().then((there) => {
      if (mounted) setEngine(there ? serverEngine : browserEngine);
    });
    return () => {
      mounted = false;
    };
  }, []);

  const repo = import.meta.env.VITE_REPO_URL;
  return (
    <>
      <header className="band">
        <div className="inner top">
          <a className="brand" href="#check">
            <Mark />
            Tupleproof
          </a>
          <nav aria-label="Main">
            {VIEWS.map(([id, label]) => (
              <a key={id} href={`#${id}`} aria-current={view === id ? "page" : undefined}>
                {label}
              </a>
            ))}
            {repo && <a href={repo}>Source code</a>}
          </nav>
        </div>
      </header>
      {view === "check" && <CheckView engine={engine} />}
      {view === "quiz" && <QuizView />}
      {view === "how" && <HowView />}
    </>
  );
}
