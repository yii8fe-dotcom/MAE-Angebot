import { useEffect } from "react";
import { readSession, writeSession } from "../sessionState";

export function useWorkspacePosition(projectId: string | undefined, view: string) {
  useEffect(() => {
    if (!projectId) return;
    const key = `position:${projectId}:${view}`;
    const saved = readSession(key, { top: 0, details: {} as Record<string, boolean> });
    let restoring = true;
    const root = document.querySelector(".app-shell");
    if (!root) return;
    function details() {
      const counts = new Map<string, number>();
      return Array.from(root!.querySelectorAll<HTMLDetailsElement>("details")).map(element => {
        const text = element.querySelector("summary")?.textContent ?? "";
        const count = counts.get(text) ?? 0;
        counts.set(text, count + 1);
        return { element, id: `${text}:${count}` };
      });
    }
    function restore() {
      for (const { element, id } of details()) {
        if (typeof saved.details[id] === "boolean") element.open = saved.details[id];
      }
      if (restoring) window.scrollTo(0, saved.top);
    }
    function toggle(event: Event) {
      const match = details().find(item => item.element === event.target);
      if (!match) return;
      saved.details[match.id] = match.element.open;
      writeSession(key, saved);
    }
    function scroll() {
      if (restoring) return;
      saved.top = window.scrollY;
      writeSession(key, saved);
    }
    const interact = () => { restoring = false; };
    const previous = history.scrollRestoration;
    history.scrollRestoration = "manual";
    root.addEventListener("toggle", toggle, true);
    window.addEventListener("scroll", scroll, { passive: true });
    for (const name of ["pointerdown", "wheel", "keydown"]) window.addEventListener(name, interact, { passive: true });
    const observer = new MutationObserver(restore);
    observer.observe(root, { childList: true, subtree: true });
    const frame = requestAnimationFrame(restore);
    const timeout = window.setTimeout(() => { restoring = false; }, 2000);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
      clearTimeout(timeout);
      root.removeEventListener("toggle", toggle, true);
      window.removeEventListener("scroll", scroll);
      for (const name of ["pointerdown", "wheel", "keydown"]) window.removeEventListener(name, interact);
      history.scrollRestoration = previous;
    };
  }, [projectId, view]);
}
