/**
 * The first-run tour.
 *
 * Shown once per browser, the first time the owner signs in - i.e. the first
 * time the app opens on this PC - and replayable from the "Tour" button in the
 * top bar. It points at the parts of the room that matter, then at Settings,
 * where every runtime knob lives. Nothing is blocked: the spotlight does not
 * take clicks, so the button being explained can be pressed during the tour.
 */

import { el } from "./ui.js";

// Bump the version to show the tour once more after a big UI change.
const SEEN_KEY = "desktopstream.tour.v1";

const STEPS = [
  {
    title: "Welcome to DesktopStream",
    body:
      "This is your room. A few short steps and your desktop is on the air. " +
      "Press Next to walk through them - you can leave at any time.",
  },
  {
    target: "#stage-frame",
    title: "The stage is your screen",
    body:
      "Whatever this PC shows appears here, encrypted, for the people you allow in. " +
      "Until you start, the stage stays empty.",
  },
  {
    target: "#start-stream-btn",
    title: "1. Start the stream",
    body:
      "Press Start stream to capture this desktop. The first launch may take a second " +
      "while the app checks which encoder your graphics card can run. " +
      "If no GPU encoder works, it uses the processor and keeps going.",
  },
  {
    target: ".controls",
    title: "2. What viewers can do",
    body:
      "Viewers choose a quality, pause, mute and go fullscreen. Each viewer gets its own " +
      "encode, so one person on a slow link does not spoil the picture for the rest.",
  },
  {
    target: "#settings-btn",
    title: "3. Set up how it streams",
    body:
      "Settings holds everything: encoder, size and frame rate, audio device, recording, " +
      "network and who may watch. Open it here, or keep the same form open on its own page.",
    links: [{ label: "Open the settings page ↗", href: "/config", external: true }],
    hint: "Saving needs the stream stopped - press Stop stream first, then save.",
  },
  {
    target: "#record-btn",
    title: "4. Record if you want a copy",
    body:
      "Record writes the stream to a file while people watch. AV1 is used when your GPU " +
      "can encode it, H.264 otherwise. Press it again to finish the file.",
  },
  {
    target: "#chat-log",
    title: "Talk while you stream",
    body:
      "Chat, reactions, friends and the viewer list live in the sidebar. " +
      "Messages reach everyone, including people who join later.",
  },
  {
    title: "You are set",
    body:
      "That is the whole setup: start the stream, point people at this address, and change " +
      "anything later in Settings. Press Tour in the top bar to see this again.",
  },
];

let steps = [];
let index = 0;

const q = (id) => document.getElementById(id);

function isVisible(node) {
  if (!node) return false;
  const rect = node.getBoundingClientRect();
  if (!node.offsetParent && rect.width === 0) return false;
  if (node.hidden || node.closest("[hidden]")) return false;
  return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < window.innerHeight;
}

async function mount() {
  if (q("tutorial")) return;
  const slot = q("tutorial-slot");
  if (!slot) throw new Error("no #tutorial-slot to mount the tour into");

  const response = await fetch("/tutorial.html", { cache: "no-cache" });
  if (!response.ok) throw new Error(`could not load the tour (HTTP ${response.status})`);
  slot.innerHTML = await response.text();
}

/** Steps whose target is not on screen (viewer account, hidden button) are dropped. */
function visibleSteps() {
  return STEPS.filter((step) => !step.target || isVisible(document.querySelector(step.target)));
}

function place(step) {
  const spot = q("tutorial-spot");
  const card = q("tutorial-card");
  const target = step.target ? document.querySelector(step.target) : null;
  const rect = target?.getBoundingClientRect();
  const shown = Boolean(rect && isVisible(target));

  q("tutorial").classList.toggle("tutorial--plain", !shown);

  if (!shown) {
    spot.hidden = true;
    card.style.top = `${Math.max(16, (window.innerHeight - card.offsetHeight) / 2)}px`;
    card.style.left = `${Math.max(16, (window.innerWidth - card.offsetWidth) / 2)}px`;
    return;
  }

  const pad = 7;
  spot.hidden = false;
  spot.style.top = `${rect.top - pad}px`;
  spot.style.left = `${rect.left - pad}px`;
  spot.style.width = `${rect.width + pad * 2}px`;
  spot.style.height = `${rect.height + pad * 2}px`;

  // Below the target when there is room, above it otherwise, then clamped so
  // the card never leaves the window.
  const gap = 16;
  const cardW = card.offsetWidth;
  const cardH = card.offsetHeight;
  let top = rect.bottom + gap;
  if (top + cardH > window.innerHeight - 12) top = rect.top - cardH - gap;
  top = Math.min(Math.max(12, top), Math.max(12, window.innerHeight - cardH - 12));
  const left = Math.min(
    Math.max(12, rect.left + rect.width / 2 - cardW / 2),
    Math.max(12, window.innerWidth - cardW - 12),
  );

  card.style.top = `${top}px`;
  card.style.left = `${left}px`;
}

function render() {
  const step = steps[index];
  if (!step) return finish();

  q("tutorial-step").textContent = `Step ${index + 1} of ${steps.length}`;
  q("tutorial-title").textContent = step.title;
  q("tutorial-body").textContent = step.body;

  const extra = q("tutorial-extra");
  extra.replaceChildren();
  if (step.hint) {
    const note = document.createElement("p");
    note.className = "tutorial__hint";
    note.textContent = step.hint;
    extra.appendChild(note);
  }
  for (const link of step.links || []) {
    const anchor = document.createElement("a");
    anchor.className = "btn btn--ghost btn--sm";
    anchor.href = link.href;
    anchor.textContent = link.label;
    if (link.external) {
      anchor.target = "_blank";
      anchor.rel = "noopener";
    }
    extra.appendChild(anchor);
  }

  const back = q("tutorial-back");
  back.disabled = index === 0;
  q("tutorial-next").textContent = index === steps.length - 1 ? "Finish" : "Next";

  place(step);
}

function next() {
  if (index >= steps.length - 1) {
    finish();
    return;
  }
  index += 1;
  render();
}

function previous() {
  if (index === 0) return;
  index -= 1;
  render();
}

function close() {
  const root = q("tutorial");
  if (root) root.hidden = true;
  document.removeEventListener("keydown", onKey);
  window.removeEventListener("resize", onResize);
  window.removeEventListener("scroll", onResize, true);
}

function onResize() {
  if (steps[index]) place(steps[index]);
}

function onKey(event) {
  if (event.key === "Escape") close();
  else if (event.key === "ArrowRight") next();
  else if (event.key === "ArrowLeft") previous();
}

function finish() {
  const remember = q("tutorial-dont-show");
  if (!remember || remember.checked) {
    try {
      localStorage.setItem(SEEN_KEY, new Date().toISOString());
    } catch {
      /* private mode: the tour simply shows again next time */
    }
  }
  close();
}

function wire() {
  q("tutorial-next").addEventListener("click", next);
  q("tutorial-back").addEventListener("click", previous);
  q("tutorial-skip").addEventListener("click", finish);
  document.addEventListener("keydown", onKey);
  window.addEventListener("resize", onResize);
  window.addEventListener("scroll", onResize, true);
}

/** Start the tour now, whatever the browser remembers. */
export async function startTutorial() {
  try {
    await mount();
  } catch {
    return;
  }

  steps = visibleSteps();
  index = 0;
  q("tutorial").hidden = false;
  wire();
  render();
  q("tutorial-card")?.focus();
}

/** Show the tour on the first sign-in in this browser, then never again. */
export async function maybeStartTutorial() {
  try {
    if (localStorage.getItem(SEEN_KEY)) return;
  } catch {
    return;
  }
  // Let the room paint first, so the tour can measure what it points at.
  requestAnimationFrame(() => startTutorial());
}

export function tourSeen() {
  try {
    return Boolean(localStorage.getItem(SEEN_KEY));
  } catch {
    return true;
  }
}
