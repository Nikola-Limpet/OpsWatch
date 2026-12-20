import { useLayoutEffect, useRef, useState } from "react";

export function useStudioSelection(key: "session" | "report") {
  const [selected, setSelected] = useState(() =>
    new URLSearchParams(window.location.search).get(key),
  );
  const [mobileDetail, setMobileDetail] = useState(Boolean(selected));
  const stage = useRef<HTMLDivElement>(null);
  const moveFocus = useRef(false);

  function navigate(id: string | null) {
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
    stage,
    select: navigate,
    back: () => navigate(null),
  };
}
