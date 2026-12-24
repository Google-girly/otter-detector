import { useEffect, useRef, useState } from "react";
import axios from "axios";
import { frameUrl } from "./supabase";
import "./Locations.css";

const TAGS = ["water", "land", "underwater"];
const NAMES = { water: "Water", land: "Land", underwater: "Underwater" };
const KEYS = { 1: "water", w: "water", 2: "land", l: "land", 3: "underwater", u: "underwater" };

const tagsOf = (box) => box.locations ?? [];
const comboOf = (box) => tagsOf(box).join("+");
const comboName = (c) => c.split("+").map((t) => NAMES[t]).join(" + ");
const firstUntagged = (item) => Math.max(0, item ? item.boxes.findIndex((b) => !tagsOf(b).length) : 0);

function matches(item, filter) {
  if (filter === "all") return true;
  if (filter === "todo") return item.boxes.some((b) => !tagsOf(b).length);
  return item.boxes.some((b) => comboOf(b) === filter);
}

// Boxes can be drawn right-to-left, which leaves a negative width or height.
const rectOf = (b) => ({
  x: Math.min(b.x, b.x + b.width), y: Math.min(b.y, b.y + b.height),
  width: Math.abs(b.width), height: Math.abs(b.height),
});

export default function Locations({ headers, onSignedOut }) {
  const [items, setItems] = useState(null);
  const [filter, setFilter] = useState("todo");
  const [list, setList] = useState([]); // indexes into items, fixed when a filter is picked so frames don't vanish mid-review
  const [pos, setPos] = useState(0);
  const [sel, setSel] = useState(0); // which otter the keys apply to
  const [last, setLast] = useState(null);
  const [size, setSize] = useState(null); // { path, w, h } of the loaded picture
  const [error, setError] = useState("");
  const [canRetry, setCanRetry] = useState(false);
  const [unsaved, setUnsaved] = useState(0);
  const dirty = useRef(new Map()); // label_id -> newest boxes still to be saved
  const saving = useRef(false);

  const open = (all, f) => {
    const next = all.flatMap((it, i) => (matches(it, f) ? [i] : []));
    setFilter(f);
    setList(next);
    setPos(0);
    setSel(firstUntagged(all[next[0]]));
  };

  useEffect(() => {
    document.activeElement?.blur(); // so Space doesn't press the tab that was just clicked
    let gone = false;
    axios.get("/api/admin/locations", { headers })
      .then((r) => { if (!gone) { setItems(r.data); open(r.data, "todo"); } })
      .catch((e) => {
        if (gone) return;
        if (e.response?.status === 401) onSignedOut();
        else setError("Couldn't load the frames. Refresh to try again.");
      });
    return () => { gone = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- load once per visit to the tab
  }, []);

  useEffect(() => {
    if (!unsaved) return;
    const warn = (e) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [unsaved]);

  const item = items?.[list[pos]];
  const box = item?.boxes[sel];

  // Fetch the next few pictures early so moving on feels instant.
  useEffect(() => {
    if (items) for (const i of list.slice(pos + 1, pos + 4)) new window.Image().src = frameUrl(items[i].path);
  }, [items, list, pos]);

  // One request at a time; quick presses on the same frame collapse into the newest.
  const flush = async () => {
    if (saving.current) return;
    saving.current = true;
    while (dirty.current.size) {
      const [id, boxes] = dirty.current.entries().next().value;
      try {
        await axios.put(`/api/admin/locations/${id}`, { boxes }, { headers });
        if (dirty.current.get(id) === boxes) dirty.current.delete(id);
        setError("");
      } catch (e) {
        const status = e.response?.status;
        const changed = status === 409 || status === 404;
        if (changed) dirty.current.delete(id);
        setCanRetry(!changed);
        setError(changed
          ? "The boxes on a frame you tagged were changed somewhere else, so its tags weren't saved. Refresh the page and tag it again."
          : status === 401
            ? "Not saved: your admin sign-in is no longer valid. Log out, sign in and tag this frame again."
            : "Not saved. Check your connection, then press Retry. Keep this page open.");
        break;
      }
    }
    saving.current = false;
    setUnsaved(dirty.current.size);
  };

  const setTags = (tags) => {
    const locations = TAGS.filter((t) => tags.includes(t));
    const boxes = item.boxes.map((b, i) => (i === sel ? { ...b, locations } : b));
    setItems((all) => all.map((it) => (it === item ? { ...it, boxes } : it)));
    if (locations.length) setLast(locations);
    dirty.current.set(item.label_id, boxes);
    setUnsaved(dirty.current.size);
    flush();
  };
  const toggle = (t) => box && setTags(tagsOf(box).includes(t) ? tagsOf(box).filter((x) => x !== t) : [...tagsOf(box), t]);

  const goFrame = (d) => {
    const to = pos + d;
    if (to < 0 || to >= list.length) return;
    setPos(to);
    setSel(firstUntagged(items[list[to]]));
  };
  const next = () => (item && sel < item.boxes.length - 1 ? setSel(sel + 1) : goFrame(1));
  const repeat = () => { if (box && last) { setTags(last); next(); } };

  useEffect(() => {
    const onKey = (e) => {
      if (e.metaKey || e.ctrlKey || e.altKey || e.target.closest?.("select, input, .admin-top")) return;
      const key = e.key.toLowerCase();
      const act = KEYS[key] ? () => toggle(KEYS[key])
        : { " ": next, r: repeat, arrowright: () => goFrame(1), arrowleft: () => goFrame(-1),
            arrowdown: () => item && setSel((sel + 1) % item.boxes.length),
            arrowup: () => item && setSel((sel - 1 + item.boxes.length) % item.boxes.length) }[key];
      if (!act) return;
      e.preventDefault();
      if (!e.repeat) act();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  if (!items) return error ? <p className="error-banner">{error}</p> : <p className="muted">Loading frames…</p>;

  const all = items.flatMap((it) => it.boxes);
  const combos = [...new Set([...all.map(comboOf), ...(filter === "todo" || filter === "all" ? [] : [filter])])].filter(Boolean).sort();
  const count = (f) => items.filter((it) => matches(it, f)).length;
  const loaded = item && size?.path === item.path;

  return (
    <div className="loc">
      <div className="toolbar">
        <select className="a-select" aria-label="Which frames to show" value={filter}
          onChange={(e) => { open(items, e.target.value); e.target.blur(); }}>
          <option value="todo">Needs tags ({count("todo")})</option>
          <option value="all">All frames ({items.length})</option>
          {combos.map((c) => <option key={c} value={c}>Has an otter in {comboName(c)} ({count(c)})</option>)}
        </select>
        <span className="muted">{item ? `Frame ${pos + 1} of ${list.length}` : "No frames"}</span>
        <span className="muted toolbar-count">
          {all.filter((b) => tagsOf(b).length).length} of {all.length} otters tagged · {!unsaved ? "Saved" : error ? "Not saved" : "Saving…"}
        </span>
      </div>

      {error && (
        <p className="error-banner" role="alert">
          {error} {canRetry && unsaved > 0 && <button className="link-btn" onClick={flush}>Retry</button>}
        </p>
      )}

      {!item ? <div className="empty-state">No frames in this group.</div> : (
        <>
          <div className="loc-frame">
            <img key={item.path} src={frameUrl(item.path)} alt={item.path}
              onLoad={(e) => setSize({ path: item.path, w: e.currentTarget.naturalWidth, h: e.currentTarget.naturalHeight })}
              onError={() => { setCanRetry(false); setError("This picture didn't load. Press Back, then Next frame, to try again."); }} />
            {loaded && (
              <svg viewBox={`0 0 ${size.w} ${size.h}`}>
                {item.boxes.map((b, i) => {
                  const r = rectOf(b);
                  const font = size.w / 60;
                  return (
                    <g key={i} className={i === sel ? "on" : ""} onClick={() => setSel(i)}>
                      <rect {...r} />
                      <text x={r.x} y={r.y > font * 1.4 ? r.y - font * 0.4 : r.y + r.height + font * 1.1} fontSize={font}>
                        {i + 1}{tagsOf(b).length ? ` ${comboName(comboOf(b))}` : " ?"}
                      </text>
                    </g>
                  );
                })}
              </svg>
            )}
          </div>

          <div className="loc-actions">
            <span className="loc-which">Otter {sel + 1} of {item.boxes.length}</span>
            {TAGS.map((t, i) => (
              <button key={t} className={`a-btn loc-tag loc-${t}`} aria-pressed={tagsOf(box).includes(t)} onClick={() => toggle(t)}>
                <kbd>{i + 1}</kbd>{NAMES[t]}
              </button>
            ))}
            <span className="loc-nav">
              <button className="a-btn" onClick={repeat} disabled={!last}><kbd>R</kbd>Same as last</button>
              <button className="a-btn" onClick={() => goFrame(-1)} disabled={pos === 0}><kbd>←</kbd>Back</button>
              <button className="a-btn" onClick={() => goFrame(1)} disabled={pos === list.length - 1}><kbd>→</kbd>Next frame</button>
              <button className="a-btn a-btn-primary" onClick={next}><kbd>Space</kbd>Next otter</button>
            </span>
          </div>
          <p className="muted">
            Tags apply to the yellow otter. Click a box or press ↑ ↓ to pick another. Water means at the surface; choose more than one if it's in both.
          </p>
        </>
      )}
    </div>
  );
}
