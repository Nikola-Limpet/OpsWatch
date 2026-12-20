import { useLayoutEffect, useRef, useState } from "react";

export function useStudioSelection(key: "session" | "report") {
  const [selected, setSelected] = useState(() =>
    new URLSearchParams(window.location.search).get(key),
  );
  const [mobileDetail, setMobileDetail] = useState(Boolean(selected));
  const [narrow, setNarrow] = useState(
    () => window.matchMedia("(max-width: 800px)").matches,
  );
  useLayoutEffect(() => {
    const media = window.matchMedia("(max-width: 800px)");
    const update = () => setNarrow(media.matches);
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  const stage = useRef<HTMLDivElement>(null);
  const moveFocus = useRef(false);

  // A delayed create response must not undo a more recent list selection.
  const revision = useRef(0);
  const [version, setVersion] = useState(0);
  function navigate(id: string | null) {
    setVersion(++revision.current);
    const url = new URL(window.location.href);
    if (id) {
      url.searchParams.set(key, id);
      setSelected(id);
    } else {
      // Keep the selection mounted so returning to the list preserves drafts.
      url.searchParams.delete(key);
    }
    window.history.replaceState(window.history.state, "", url);
    moveFocus.current = window.matchMedia("(max-width: 800px)").matches;
    setMobileDetail(Boolean(id));
  }

  useLayoutEffect(() => {
    if (!moveFocus.current || !stage.current) return;
    moveFocus.current = false;
    const list = stage.current.querySelector<HTMLElement>(
      ".studio-sessions, .studio-saved-reports",
    );
    const target = mobileDetail
      ? stage.current.querySelector<HTMLElement>(".studio-back")
      : (list?.querySelector<HTMLElement>('[aria-pressed="true"]') ?? list);
    target?.focus();
  }, [mobileDetail, selected]);

  return {
    selected,
    mobileDetail,
    visible: !narrow || mobileDetail,
    stage,
    select: navigate,
    selectCreated: (id: string) => {
      if (version === revision.current) navigate(id);
    },
    back: () => navigate(null),
  };
}
