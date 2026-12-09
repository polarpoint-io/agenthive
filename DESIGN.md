# AgentHive design system

The review UI is one hand-written HTML file with no build step, served
by `server.py` at `/ui` and by nginx in the standalone container. That
constraint shapes everything here: there is no Tailwind, no component
library and no token pipeline, so the system has to be small enough to
hold in your head and enforced by convention rather than by a compiler.

Scope: the review UI (`ui/index.html`) and the brand mark. The Grafana
dashboard and the Marp deck have their own conventions and are out of
scope.

---

## Principles

1. **Contrast is a measurement, not an opinion.** Every colour pair in
   this document has a computed ratio next to it. A pair that has not
   been measured is not in the system.
2. **Visual weight matches consequence.** Approve publishes a note to
   the whole team; reject costs nothing. The filled button is the
   consequential one, which is why reject is quiet even though green
   normally means safe.
3. **One mechanism per job.** One focus ring, one chip, one card. A
   second variant needs a reason written down here.
4. **The queue is the product.** Everything else in this UI is
   occasional. Hierarchy decisions break in favour of the reviewer
   working through pending memory.

---

## Tokens

### Colour

Two palettes, switched by `prefers-color-scheme`. Semantic names only -
no `--blue-500`, because the point of the token is what it means.

| Token | Dark | Light | Used for |
|---|---|---|---|
| `--bg` | `#0f1115` | `#f5f6f8` | Page background |
| `--panel` | `#161922` | `#ffffff` | Card surface |
| `--panel-2` | `#1d2130` | `#f0f1f4` | Inset surface: inputs, chips, queue items |
| `--border` | `#2a2f3d` | `#dde1e8` | All borders and rules |
| `--text` | `#e7e9ee` | `#1a1d24` | Body text |
| `--muted` | `#8b93a7` | `#5b6472` | Secondary text, metadata |
| `--accent` | `#5b8def` | `#3568d4` | Accent **text** and icons |
| `--good` | `#3fbf6f` | `#1f9d54` | Positive **text** and borders |
| `--bad` | `#e05a5a` | `#c8392f` | Negative **text** |
| `--warn` | `#e0a95a` | `#a86a12` | Attention **text** and borders |
| `--accent-fill` | `#2c5fc4` | `#2d59b8` | Accent **background** under white text |
| `--good-fill` | `#15733f` | `#157741` | Positive **background** under white text |
| `--bad-fill` | `#a8322b` | `#b0322a` | Negative **background** under white text |
| `--focus` | `#8fb4ff` | `#1b4ba8` | Focus ring |

#### Why `-fill` exists

The single most important rule here. A colour bright enough to read as
text on a dark background is **too bright to sit under white text**.
Before this split, every button in the dark theme failed WCAG AA:

| Pair | Was | Now |
|---|---|---|
| White on accent | 3.23:1 ❌ | 5.93:1 ✅ |
| White on good (the approve button) | 2.36:1 ❌ | 5.91:1 ✅ |
| White on bad | 3.63:1 ❌ | 5.42:1 ✅ |

**Rule:** `--accent`, `--good`, `--bad` and `--warn` are for text,
borders and icons. `--accent-fill`, `--good-fill` and `--bad-fill` are
for backgrounds that carry white text. Never swap them.

#### Measured contrast

| Pair | Dark | Light | Required |
|---|---|---|---|
| `--text` on `--bg` | 15.56:1 ✅ | 14.9:1 ✅ | 4.5 |
| `--muted` on `--panel` | 5.71:1 ✅ | 5.98:1 ✅ | 4.5 |
| `--muted` on `--panel-2` | 5.20:1 ✅ | 5.6:1 ✅ | 4.5 |
| White on `--accent-fill` | 5.93:1 ✅ | 6.50:1 ✅ | 4.5 |
| White on `--good-fill` | 5.91:1 ✅ | 5.60:1 ✅ | 4.5 |
| `--text` on `--panel-2` (secondary button) | 13.17:1 ✅ | 13.4:1 ✅ | 4.5 |

Anything added to this palette gets measured and added to this table
before it ships. `tests/` does not enforce this yet - that is the open
question at the bottom.

### Typography

System stack: `-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
sans-serif`. No webfont, because the UI is served from a container with
no CDN access and a FOIT on an admin tool is not worth the download.

| Role | Size | Weight | Line height |
|---|---|---|---|
| Page title (`h1`) | 20px | 700 | 1.5 |
| Card heading (`h2`) | 15px | 600 | 1.5 |
| Queue item title (`.node .title`) | 15px | 600 | 1.35 |
| Body | 14px | 400 | 1.5 |
| Secondary (`.sub`, `.meta`) | 13px / 12px | 400 | 1.5 |
| Chip, pill | 11px | 400 | 1 |
| `kbd` | 11px | 400 mono | 1 |

11px is the floor and is used only for chips, which are short, high
contrast and never the only place a fact appears.

`h2` was 14px - identical to body text - until the hierarchy audit.
A heading the same size as the text under it is not a heading.

### Spacing, radius, motion

| Token | Value | Used for |
|---|---|---|
| Card padding | 18px | `.card` |
| Queue item padding | 14px (16px left) | `.node`, extra left for the status edge |
| Row gap | 8px | `.row` |
| Stack gap | 10-20px | Between cards and queue items |
| Radius, card | 10px | `.card` |
| Radius, item | 8px | `.node` |
| Radius, control | 6px | buttons, inputs |
| Radius, pill | 999px | `.pill`, `.chip` |
| Transition | 120ms ease | Button `filter` only |

Motion is deliberately almost absent. This is a tool somebody uses for
ten minutes a day; animation here is latency with extra steps.

---

## Components

### Button

| Variant | Class | Use when |
|---|---|---|
| Primary | *(none)* | The main action in a card |
| Approve | `.good` | Publishing a note to the team |
| Reject / secondary | `.secondary` | Cheap, reversible, or the quiet half of a pair |
| Danger | `.danger` | Destructive and not easily undone |

**States**

| State | Visual | Notes |
|---|---|---|
| Default | `-fill` background, white text, 36px min height | |
| Hover | `filter: brightness(1.15)` | 120ms |
| Active | `filter: brightness(.92)` | |
| Focus | 2px `--focus` ring, 2px offset | `:focus-visible` only, so a mouse click does not leave a ring |
| Disabled | `opacity: .5`, `cursor: not-allowed` | |

**Accessibility**: native `<button>`, so role and keyboard come free.
Minimum target 36px tall - below the 44px mobile guideline, which is
accepted because this is a desktop admin tool and the queue is
keyboard-driven.

| ✅ Do | ❌ Don't |
|---|---|
| Use `.secondary` for reject | Use `.danger` for reject - rejecting is the normal, cheap outcome and red makes it look like a mistake |
| Let the filled button be the consequential one | Fill both buttons in a pair |

### Chip

A small, non-interactive label on a queue item.

| Variant | Class | Meaning |
|---|---|---|
| Neutral | `.chip` | Tier, tag, date |
| Attention | `.chip.attention` | Reserved tag - automation must not touch this |
| Wanted | `.chip.wanted` | Somebody searched for this and found nothing |

Chips use the **text** colour tokens with a 12%-alpha background of the
same hue, so they stay legible without a `-fill` variant.

### Queue item (`.node`)

The most important component in the UI.

| Part | Rule |
|---|---|
| Title | 15px/600, its own element. **Never** inside `.meta` - it is the only field retrieval matches on, and it was styled as metadata until the hierarchy audit |
| Status edge | 3px left border: `--warn` for attention, `--good` for wanted, `--border` otherwise |
| Meta | Chips only, no prose |
| Body | 13px, `max-height: 15em`, scrolls - one enormous note must not push the rest of the queue off screen |
| Selected | `--focus` border plus a 1px ring |

**Keyboard**: `j`/`k` move, `a` approve, `r` reject. Handlers ignore the
event when focus is in an input, so typing a rejection reason never
approves something.

### Grade badge

A single letter saying what an agent would get out of a note
(`governance.usefulness`). 22px square, monospace, colour before text -
a reviewer scanning forty items reads the colour.

| Grade | Class | Colour | Means |
|---|---|---|---|
| A | `.grade.a` | `--good` | Proven in practice |
| B | `.grade.b` | `--good` | Well formed, not yet confirmed |
| C | `.grade.c` | `--warn` | Usable, thin |
| D, E | `.grade.d` `.grade.e` | `--bad` | An agent would be no better off |
| none | `.grade.none` | `--muted` | Written before grading existed |

The badge carries the meaning in its `title`, and the two worst reasons
render underneath the body as `.why`. A grade with no explanation is a
number from a black box, and nobody acts on those.

**Never** show a grade without the reasons available. **Never** use the
grade to hide a note - it orders and filters, it does not gate.

### Queue toolbar

Select-all, bulk approve/reject, a grade filter and an order control, in
one row above the queue.

| Rule | |
|---|---|
| Bulk buttons | Disabled at zero selection, never hidden - a control that vanishes is one you have to rediscover |
| Select-all | Acts only on what the filter shows. Ticking it while a filter is on must not silently select hidden notes |
| Approve | Confirms, because it publishes to the whole team |
| Reject | Does not confirm. It is cheap and undoable, and a confirm on the cheap action is the friction that stops queues being worked |
| Undo | Appears after any bulk action and stays until the next one |

### Pill (count)

| Variant | Class | Meaning |
|---|---|---|
| Waiting | `.pill.waiting` | Count > 0, amber |
| Clear | `.pill.clear` | Count == 0, green |
| Role | `.pill.admin` | Marks an admin-only area |

A queue of forty used to look exactly like a queue of none. The count
escalates now.

### Empty state

`.empty-state`: a bold line saying what the state means, then one line
of what happens next. "Queue clear" rather than "Nothing pending." - an
empty queue is the good outcome and should not read like a failed load.

---

## Brand mark

| Rule | |
|---|---|
| Files | `static/icon.svg` (agenthive), `docs/icon.svg` (agenthive-mcp); small cut alongside as `icon-small.svg` |
| Minimum size | 24px for the full mark; below that use the small cut |
| Clear space | Half the mark's height on every side |
| Meaning | Four cells of a comb, one solid. The solid cell is the approval gate: most of what an agent writes stays pending, and the reviewed one is the only thing served |
| Background | Works on `--bg` and `--panel` in both themes without a variant |
| Colours | `--accent` and `--good` only |

| ✅ Do | ❌ Don't |
|---|---|
| Use the small cut below 24px | Shrink the full mark into a smudge |
| Keep the two-colour palette | Recolour per context |
| Pair with the wordmark set in the system stack | Set the wordmark in a display face |

---

## Open questions

- **Nothing enforces the token rules.** `tests/contracts/` does not
  exist here. A contract test that fails on a raw hex outside `:root`,
  an off-scale size, or a colour pair under 4.5:1 would stop this
  document drifting from the stylesheet. That drift is the normal
  failure mode of a design system, and right now there is no guard.
- **36px touch targets** are below the 44px guideline. Fine for a
  desktop tool; revisit if the queue is ever worked on a tablet.
- **No dark/light override.** The UI follows the OS. Somebody who wants
  the other one has no way to ask.
