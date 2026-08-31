# Example brief — Tactical HUD

Example write-up from the shipped tactical-HUD dataset. Player-facing.

## What the HUD must do

A top-down fight is a reading problem first. In the second you fire, the player needs: what can shoot, at what, how soon, and what dies if they wait. World-space carries aim, range, and threat. Screen chrome carries persistent state — weapon groups, reload, abilities, ship ops. Anything that does not answer those questions is covering the fight.

## Critical UX rules

- **Status visible without hunting.** Nielsen #1: timely feedback on system state, or the player cannot decide what to do next. (Starsector: flux/hull on the ship *and* the panel.)
- **Recognition over recall.** Nielsen #6: label the hotkey, group mode, and action where they are used. (CoH 3 command card; Shadow Gambit numbered orbs.)
- **Chrome on the edge; middle empty.** XCOM 2’s shot HUD was cut vertically so more of the world stayed visible (Hannah Montgomery, Firaxis). (AoE IV slim frame vs Jagged Alliance 3’s radial + portraits + hotbar.)
- **World-space for spatial facts, chrome for persistent state.** Range, aim, incoming fire belong on the field; group mode and DPS do not. (Door Kickers 2 waypoints vs BATTLETECH paper-doll + weapon table.)
- **Color is a backup, never the only channel.** WCAG 1.4.1 / Game Accessibility Guidelines: no essential state by a fixed colour alone — pair with shape, fill, position, or text. (Heat Signature: room tint *plus* keycard icons.)
- **One glance, one job.** Nielsen #8: every extra unit of information competes with the relevant units and diminishes their visibility. (Into the Breach danger tiles vs AI War 2’s stat-wall tooltip.)
- **Tooltips show; they do not lecture.** Subset spent half of *Into the Breach*’s four years on UI. Playtesters bounced off three-sentence weapon text; an animation of the actual unit “is a thousand times more effective” (Ma / Davis, RPS). Verb first. Numbers second.
- **High-frequency status lives near the reticle.** *Dreadnought* moved health/energy from corners to arcs around the crosshair (Janoschek, *Game Developer*, 2016).
- **Group weapons; do not icon every gun.** Starsector shows arcs, range, fire mode, and autofire for the *selected* group. Cosmoteer added part control groups (0.9.6) for the same reason. Row-per-hardpoint is GSB2 / Nexus density.
- **Builder and combat are different jobs.** Swap the palette. Do not stack weld tools on a live reticle. (Avorion ghost-block sidebar vs Cosmoteer’s paused combat bar.)
- **Preview the shot when you can.** If the outcome is knowable, draw it in world-space before commit. (ItB attack arrows; Fire Emblem forecast. Highfleet analog soup does not.)
- **Do not add an icon every time a tester misses something.** Davis: a year and a half in, ItB was “just an icon mess.” Ma: they sacrificed cool ideas for clarity every time. Edit down.

## Aesthetic highlights

- High-contrast silhouettes that read as one body against space (Cosmoteer, Reassembly, Endless Sky).
- Thin edge chrome; battlefield is the hero (AoE IV, Hades II, FTL).
- One accent for “you,” one for “them,” reserved red for failure (Starsector gold/cyan vs red).
- Large, few typefaces. Numerals you can read in motion (Wargroove 2 on-tile HP; ItB power-grid bar).
- Nameplates that hug the unit (Deserts of Kharak; Ultimate Admiral tags).
- Status as shape or fill, readable in peripheral vision (XCOM 2 segmented flags; FTL power pips).
- Ability icons with the hotkey on the tile (XCOM 2, Shadow Gambit).

## Aesthetic lowlights

- Chrome that covers the fight (Jagged Alliance 3; BATTLETECH).
- Muddy palettes that swallow bars and hulls (Battle Brothers).
- Icon soup (ItB’s discarded state; Highfleet belts + schematics).
- Tiny type over a moving, blooming background.
- Skeuomorphic bezels that add no state (Nexus-era fleet tabs).
- Rainbow status lights: when every color is important, none is.
- Builder tools left on in combat; tooltips that hide the target (Phoenix Point; AI War 2).

## Example application (modular ship combat, Infinite Empire-class)

- **WEAPONS panel.** Starsector group list: name, count, fire mode, one reload. Collapse idle groups. A row per hardpoint will not survive a modular hull.
- **Tooltips-on-everything stays.** Verb first, two numbers, no paragraph. Never cover the reticle or the target module. A third sentence means the control is wrong.
- **Targeting reticle is the locus of attention.** Ready/reload of the *active* group belongs beside it, not only in WEAPONS. Range and valid-target state are world-space.
- **Ability bar.** XCOM / CoH: 4–8 slots, hotkey on the tile, dim when dead. Must not grow into a second WEAPONS panel.
- **Split-weld builder vs combat.** Two skins. Combat: groups, reticle, abilities, ops. Builder: grid, weld, module stats. No weld ghosts in a gunfight.
- **Rainbow lights.** Ship lighting is not a status language. WCAG 1.4.1: color cannot be the only channel. Encode group / damage / ready with fill, shape, or position; hue is emphasis.
- **Reload bar.** One bar per group, FTL charge-slot logic. Per-barrel bars become soup the moment the hull grows.
- **Operations / speed / DPS.** Edge ticker, AoE4-resource quiet. Live DPS next to the reticle competes with aim. Put DPS in the tooltip or a post-pass readout.

## Sources

Nielsen heuristics #1, #6, #8. WCAG 2.2 SC 1.4.1; Game Accessibility Guidelines (colour-alone). Wiltshire, ItB UI, *RPS* (Ma/Davis). Janoschek, Dreadnought HUD, *Game Developer* 2016. Montgomery, XCOM 2 UI. Destler, Cosmoteer 0.9.6; Starsector wiki Combat Screen.
