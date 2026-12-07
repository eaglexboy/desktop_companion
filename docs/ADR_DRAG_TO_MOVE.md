# Architecture Decision Record: Drag the Companion to a New Spot

* **Status:** Proposed. Not implemented.
* **Date:** 2026-12-03
* **Deciders:** Architecture & Core Engineering Team
* **Related:** [SPEC_OVERLAY.md](SPEC_OVERLAY.md), [SPEC_BRAIN.md](SPEC_BRAIN.md) (placement, IPC), [ADR_MULTI_USER.md](ADR_MULTI_USER.md)

---

## 1. Context

The companion's position is chosen by the daemon. `choose_position()` (`brain/presence/placement.py`) tries the four corners of the active window's screen, bottom-right first, moves to another screen for a fullscreen or maximized window, and sends the result as `set_position`. The overlay only obeys. A user who does not want the companion in the bottom corner, because something they need is there or because they prefer it elsewhere, has no way to say so.

Three facts shape the design:

* The overlay is a **layer-shell surface** anchored top-left and positioned by its margins (`slideX`/`slideY` in `overlay/qml/Main.qml`). The compositor offers no interactive move for such a surface, so the overlay has to move itself from pointer events.
* A layer-shell surface **belongs to one output**. Changing monitor destroys and recreates it.
* The daemon sends a new position **on every window change**. A drag that only the overlay knows about would be undone by the next window switch.

The input region already covers only the box around the body (and the input bar when open), so that box is a natural handle and clicks elsewhere still reach the windows behind.

## 2. Decision

1. **Drag the body to move it.** Holding the left button on the companion and moving past the platform's drag distance (`Qt.styleHints.startDragDistance`) starts a drag; the companion follows the pointer until release. A press that does not move that far does nothing, as today. The handle is the existing input region around the body; the input bar keeps its own pointer handling. No modifier key and no "move mode".

2. **The dropped spot is home, and the companion still gets out of the way.** The pin is where the companion belongs, across window switches and restarts. It leaves that spot while the active window needs it and **returns when the spot is clear**. Without a pin, placement is exactly as today. Only the user changes the pin.

3. **Avoidance is horizontal.** The companion's height on the screen stays the pin's `y`; only `x` (and, as a last resort, the screen) changes. The active window blocks a position when it overlaps the companion's height and comes within `margin_px` of it horizontally. In order:

    | | Condition | The companion |
    |---|---|---|
    | a | The window does not block the pin | Is at, or returns to, the pin |
    | b | Room on **its own side** of the window | Is pushed along ahead of the approaching edge, keeping `margin_px` clear |
    | c | No room there, room on the **opposite side** | Runs **behind the active window** to that side, or in front of all windows if that is not possible (decision 10) |
    | d | No room on either side, second screen | Goes to that screen, to the edge **nearest** the one it left, at the same height |
    | e | No room, no second screen | Maximized or wide window: stays at the pin, on top. Fullscreen: hidden, as today |

    "Its own side" is decided by whether the companion's center is left or right of the window's center. "Room" means the companion and the gap fit between the window edge and the screen edge. For a window that is activated already covering the pin, the same rows apply with no push to watch: it runs to the spot. A fullscreen window leaves no room on either side, so it falls to d or e.

    Any trip on the same screen whose path crosses the window, including the return home, is made the same way as row c. The trip to another screen (row d) is made in front, as today. With more than two screens, `display_affinity` picks the one for row d. On a second screen the same rows apply against whatever is active there. For screens stacked vertically, "nearest side" is the facing top or bottom edge and `x` is kept.

    **A drop is respected.** Dropping the companion onto the active window does not make it leave at once: avoidance for that drop starts when the window next moves or is resized, or another window is activated.

4. **The daemon owns the pin.** Placement stays in one place:

    * Overlay to brain, on release: `companion_moved {screen_name, x, y}`, where `x`, `y` are the avatar's top-left **local to that screen** (not including the headroom above it).
    * Overlay to brain, from the tray: `companion_position_reset {}`.
    * Brain to overlay: `set_position` gains `pinned: bool` and `style`: `run` (today's turn and run), `nudge` (a short slide with no turn, for row b) or `behind` (a run made behind the active window, sent with that window's rectangle, local to the screen).

    Both new messages are accepted only from a client of type `overlay`. The brain saves the pin, then immediately recomputes and broadcasts `set_position`, so the overlay ends up wherever the brain says, including after clamping. A drop is not a conversation: nothing is said, and no memory or personality state changes.

5. **Storage.** `<deploy_dir>/companion_position.json`:

    ```json
    { "format": 1, "screen_name": "DP-1", "x": 1630, "y": 412 }
    ```

    It is per user, as the rest of the deploy directory is, and independent of which character or look is active. Coordinates are local to the screen so that rearranging monitors does not move the companion. They are **clamped when used**, not when saved, so a temporary lower resolution or a larger avatar does not lose the spot. If the named screen is not connected, placement is automatic until it returns. A missing or damaged file means no pin; it never stops the brain starting. `config.toml` is not written.

6. **Placement stays pure.** `choose_position()` gains optional `pin` and `current` (where the companion is now) arguments and returns the position and `style`. With no pin, or with the pinned screen absent, it behaves as today.

7. **Reset from the tray.** The tray menu gains **Return to automatic placement**, shown only while pinned. It deletes the file and the companion runs back to its corner. This is the only way back, apart from deleting the file.

8. **Behaviour in the overlay during a drag.**
    * **The pointer shows drag mode:** it becomes a closed hand (`Qt.ClosedHandCursor`) once the drag distance is passed, and returns to normal on release or if the drag is cancelled. A plain click never changes it. This is the stand-in for a carried or dangling animation, which will replace it when that comes into scope. Both start and end from the same drag state, so the swap touches nothing else.
    * `set_position` messages are held while dragging and the held one is discarded on release, since the brain answers the drop with a fresh one. Nothing is avoided while the button is held.
    * Any slide in progress is stopped. A press during a cross-monitor run is ignored.
    * A sitting or sleeping companion gets up, as for other activity. No run or turn animation plays while dragged; the idle continues.
    * The speech bubble and permission prompt follow, as they already follow `slideX`/`slideY`.
    * The avatar is kept inside the screen's edges.
    * On release the overlay updates `lastPlacement` and `currentScreenName` before sending, so "Show companion", display recovery and the brain's reply all use the new spot without a jump or a cross-screen run.

9. **Across monitors: it changes screen on release.** With screen A on the left and B on the right, dragging from A towards B:

    1. The companion follows the pointer to A's right edge and stops there, while the pointer carries on into B.
    2. Released with the pointer over B, it disappears from A and appears on B where the pointer is (keeping the grab offset, clamped inside B), with no run animation.
    3. That spot on B is the new pin: saved, restored after restart, and avoidance now works on B, with A as the second screen.
    4. Released with the pointer still over A, or over no screen, it stays on A.

    The surface is not re-created on B during the drag because that would drop the pointer grab and end the drag.

10. **Running behind only the active window.** Layer-shell cannot stack a surface between two normal windows, so the surface does not change layer or order. Instead the overlay **does not draw the part of the avatar that overlaps the active window's rectangle** during a `behind` trip. The companion disappears into one edge of that window and comes out of the other, while every other part of the screen is unaffected. The hidden part takes no clicks. The window's rectangle is updated if it moves during the trip, and the whole avatar is drawn again on arrival, or if the trip is cancelled or replaced. The speech bubble and permission prompt are never hidden this way.

    **If that is not possible,** because the effect cannot be made to work cleanly or the window's rectangle is not known, the companion **runs in front of all windows** to the other side. It is never put behind any window other than the active one.

## 3. Implementation notes

**The main technical risk is jitter.** Pointer coordinates on Wayland are local to the surface, and the surface is what is moving. The simple method is to remember where in the surface the press landed and, on each motion event, add `current - pressed` to `slideX`/`slideY`. Margin changes take effect asynchronously, so events delivered before the compositor has applied the last move can be counted twice, causing overshoot or oscillation.

**Spike this first, on KWin, before building anything else.** Apply at most one move per rendered frame. If it still jitters, the fallback is to enlarge the same surface to the whole output for the length of the drag and move the avatar inside it, which gives stable coordinates and keeps the pointer grab. The fallback costs more: window size, input region and avatar anchoring all assume the surface is the size of the avatar.

**Spike the run behind too.** A masked layer over the avatar's content (an inverted `MultiEffect` mask is the likely tool) should do it. Confirm on KWin that the hidden edge stays lined up with the window's edge while the surface is moving, since the surface position and its contents could be a frame apart, and that the 3D view keeps its transparency and frame rate. If any of that fails, ship the run in front.

**Following an approaching window needs faster telemetry.** `adapters/kwin/contents/code/main.js` waits for 100 ms of quiet before sending, so during a continuous move or resize it sends nothing until the window stops. It must send at a steady rate while the window changes (about every 50 to 100 ms) plus once at the end, and must also watch the window that is already active when the script loads. The brain then broadcasts only when the result changes.

**Repeated moves must not restart the turn.** `slideTo()` turns first and restarts that delay on every call, so a stream of positions faster than the turn would never start moving. `nudge` retargets the slide directly. A sitting companion stands once, and later positions update where it will go.

Changes by area:

| Area | Change |
|---|---|
| `overlay/qml/Main.qml` | Pointer handling over the body, drag state, holding `set_position`, drop and re-home, tray item, `nudge` and `behind` moves |
| `adapters/kwin/contents/code/main.js` | Steady-rate reporting during move and resize |
| `overlay/src/ipc_client.{h,cpp}` | Send the two messages; pass `pinned` through |
| `overlay/src/window_mask_helper.{h,cpp}` | Leave the hidden part out of the input region |
| `brain/ipc/server.py` | Payload models and callbacks for the two messages; the new `set_position` fields |
| `brain/presence/placement.py` | `pin` and `current` arguments, the horizontal rules, `style` |
| New `brain/presence/pin.py` | Load, save (atomic replace) and delete the file |
| `brain/pipeline.py`, `brain/main.py` | Hold the pin in app state, pass it to placement, recompute on change |
| `docs/SPEC_BRAIN.md`, `docs/SPEC_OVERLAY.md` | Placement rules and the new messages |

`companion_moved` before any desktop telemetry has arrived is still saved; it is applied when the screen layout is first known.

**Tests.** Unit tests for each row of the table in decision 3, the respected drop, clamping, absent screen, and a missing or damaged file; IPC tests that the messages are refused from non-overlay clients. Manual checks on KWin: the closed-hand pointer appears and clears, including while the pointer is over another screen, smoothness, drop on each monitor including different scale factors, restart, fullscreen enter and leave, unplugging the pinned monitor, screen lock and wake, and a drag while it is speaking and while a permission prompt is open, slow and fast window moves toward it from both sides, and a run behind a window.

## 4. Consequences

* A pinned companion moves differently from an unpinned one: sideways from its home, where an unpinned one still jumps between corners.
* The hidden area is the window's plain rectangle, so rounded corners and shadows will not match exactly.
* The push is not instant. A window moved quickly can overlap the companion briefly before it gets clear.
* Only the **active** window is avoided, as today. Example: a maximized window on A sends the companion to B; activating a window on B then lets it return home to A, on top of the maximized window.
* There is a new piece of persistent state, and the tray item's presence shows whether it applies.
* The body box is a rectangle, so a press just beside the model also grabs it. This is the area that already takes clicks.
* Dragging and the run behind are to be verified on KWin, the one supported compositor.

## 5. Alternatives considered

* **A pin that never avoids windows.** Simpler, but gives up the non-intrusive behaviour.
* **Staying where it was pushed.** The companion would drift from the chosen spot with every window move.
* **A stand-in picture on the other screen during a drag,** so the companion appears to cross as the pointer does. It needs a second surface and can be added later without changing the rest.
* **Moving the surface to the bottom layer for the run.** Easy, but puts the companion behind every window, not just the active one.
* **Snap to one of the four corners.** Easier and keeps avoidance, but only answers "a different corner", not "a different place".
* **A `[presence] corner` config setting.** No pointer work, but needs a file edit and a restart.
* **Overlay-only position.** The overlay would have to ignore the daemon and keep its own persistence, splitting placement between two components and complicating other clients.
* **A modifier key or a "Move" tray mode.** Fewer accidental moves, but undiscoverable; the drag threshold is enough protection.

## 6. Out of scope

A carried or dangling animation (the closed-hand pointer of decision 8 stands in until then), a drag from touch input, separate pins per screen or per virtual desktop, avoiding windows other than the active one, changing how an unpinned companion moves, snapping to edges, and moving it by voice or chat.
