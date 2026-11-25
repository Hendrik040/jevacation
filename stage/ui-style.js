/**
 * The styles of the page's own interface: the overlay, the tray, the badges, the typing box and the help card.
 *
 * They are text in a module, not a file, so they can be adopted by the shadow root at once, before
 * the first paint. All sizes are pixels of the 1920 by 1080 frame, which is scaled as a whole.
 *
 * Where things sit, and why: every slide keeps its main content between x 128 and 1792 and between
 * y 128 and about 915 (measured over all 29 slides, the live window of the fan-out slide being the
 * lowest). The overlay is a band above y 125. The talking points and the tray share one band below
 * y 939, which covers the footer line (it holds no main content) whole, so no half-hidden line of
 * text peeks out between two panels. With the overlay and the tray off both bands are gone.
 */
export const UI_CSS = `
:host {
  all: initial;
  position: absolute;
  inset: 0;
  display: block;
  pointer-events: none;
  color: #FEFEFE;
  font-family: 'Inter', 'Helvetica Neue', Arial, sans-serif;
  font-size: 22px;
  line-height: 1.15;
  --pink: #F386A1;
  --ink: #161616;
  --paper: #FEFEFE;
  --mute: #C9C9C9;
  --warn: #FFD23F;
  --mono: 'Fragment Mono', 'DejaVu Sans Mono', 'Courier New', monospace;
}
* { margin: 0; padding: 0; box-sizing: border-box; }
[hidden] { display: none !important; }
button { font: inherit; color: inherit; background: none; border: 0; cursor: pointer; pointer-events: auto; }

/* ---------------------------------------------------------------- overlay: the band at the top */
.top {
  position: absolute; left: 0; top: 0; width: 1920px; height: 122px;
  background: #161616;
  border-bottom: 3px solid var(--pink);
  display: grid;
  grid-template-columns: 500px 1fr 500px;
  grid-template-rows: 30px 76px;
  column-gap: 28px; row-gap: 4px;
  padding: 6px 20px 4px;
}
/* The totals stand to the right of the badges and give way to them (ui-overlay.js, fitTotals). */
.totals {
  grid-column: 1 / 4; grid-row: 1; justify-self: end; align-self: center;
  font-family: var(--mono); font-size: 20px; color: var(--mute); white-space: nowrap;
}
.heard { grid-column: 1; grid-row: 2; overflow: hidden; }
.heard .k, .decision .k { font-family: var(--mono); font-size: 18px; color: var(--pink); text-transform: uppercase; letter-spacing: 0.04em; }
.heard .words {
  font-size: 22px; line-height: 25px; height: 50px; overflow: hidden;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow-wrap: anywhere;
}
.bars { grid-column: 2; grid-row: 2; display: grid; grid-template-columns: 1fr 1fr; grid-auto-rows: 36px; column-gap: 28px; row-gap: 4px; align-content: start; }
.bar { display: grid; grid-template-columns: 1fr auto auto; column-gap: 10px; align-items: center; min-width: 0; }
.bar .who { font-size: 21px; line-height: 23px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bar .who b { font-weight: 600; color: var(--pink); }
.bar .dots { display: flex; gap: 4px; }
.bar .dots i { width: 10px; height: 10px; border: 2px solid var(--paper); border-radius: 50%; }
.bar .dots i.on { background: var(--paper); }
.bar .num { font-family: var(--mono); font-size: 23px; line-height: 23px; font-weight: 700; min-width: 58px; text-align: right; }
.bar .track { grid-column: 1 / -1; position: relative; height: 9px; background: #4A4A4A; }
.bar .fill { position: absolute; left: 0; top: 0; bottom: 0; background: var(--paper); }
.bar.picked .fill { background: var(--pink); }
.bar .mark { position: absolute; top: -4px; width: 4px; height: 17px; margin-left: -2px; background: var(--warn); }
.decision { grid-column: 3; grid-row: 2; overflow: hidden; }
.decision .text {
  font-size: 21px; line-height: 24px; max-height: 48px; overflow: hidden;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow-wrap: anywhere;
}
.decision .text b { font-family: var(--mono); font-weight: 700; color: var(--pink); }
.decision .head { display: flex; gap: 14px; align-items: baseline; white-space: nowrap; overflow: hidden; }
.decision .cost { font-family: var(--mono); font-size: 19px; color: var(--mute); overflow: hidden; text-overflow: ellipsis; }
/* Director offline: what was heard and answered last is old news, so it steps back. */
.top.stale .heard .words, .top.stale .bars { opacity: 0.35; }

/* ---------------------------------------------------------------- badges: top left, above the band */
/* The row may take the whole width: the session totals to its right give way (ui-overlay.js, fitTotals). */
.pills { position: absolute; left: 20px; top: 6px; height: 30px; max-width: 1880px; display: flex; gap: 8px; align-items: center; }
.pill {
  height: 30px; padding: 0 12px; display: flex; align-items: center; white-space: nowrap;
  font-size: 19px; font-weight: 600; letter-spacing: 0.02em;
  background: #3A3A3A; color: var(--paper); border-radius: 4px; overflow: hidden; text-overflow: ellipsis;
}
.pill.sim {
  background: repeating-linear-gradient(135deg, var(--warn) 0 14px, #F5B700 14px 28px);
  color: #111; font-size: 21px; font-weight: 800; text-transform: uppercase; border: 2px solid #111; flex: none;
}
.pill.offline { background: #D7263D; flex: none; }
/* Short badges are never cut: "Tal" or "Pau" would say nothing. */
.pill.mode, .pill.paused { flex: none; }
.pill.mode.qa { background: var(--pink); color: #111; }
.pill.paused { background: var(--warn); color: #111; }
/* Its text is fixed and short. The reason is in its title, and the decision in the band says what failed. */
.pill.manual { background: #D7263D; flex: none; }
/* The countdown must stay readable when the row is full: the microphone badge is the one that shrinks. */
.pill.hold { background: #2F5D8C; font-family: var(--mono); flex: none; }
/* Its full text is at the bottom of the screen when the microphone fails (micNotice), so it may be cut, but not to nothing. */
.pill.mic { display: block; line-height: 30px; flex: 0 1 auto; max-width: 640px; min-width: 190px; }
.pill.mic.listening { background: #1B7F4D; }
.pill.mic.warn { background: #7A5C00; }
.pill.mic.error { background: #8C2F39; }
button.listen { height: 30px; padding: 0 12px; font-size: 19px; font-weight: 600; background: var(--paper); color: #111; border-radius: 4px; white-space: nowrap; flex: none; }
/* Without the band behind them the badges need their own edge to stay readable on a white slide. */
.pills.bare .pill { box-shadow: 0 0 0 2px rgba(0, 0, 0, 0.55); }

/* ---------------------------------------------------------------- bottom: talking points and tray */
.bottom {
  position: absolute; left: 0; top: 939px; width: 1920px; height: 141px;
  background: #161616; border-top: 3px solid var(--pink);
  padding: 4px 16px 4px 20px; display: flex; align-items: flex-start; gap: 24px;
}
.notice { flex: 0 1 960px; min-width: 0; border-left: 6px solid #D7263D; padding: 2px 0 0 14px; }
.notice b { display: block; font-size: 23px; line-height: 28px; font-weight: 700; color: var(--paper); }
.notice p { font-size: 21px; line-height: 25px; color: var(--paper); max-height: 100px; overflow: hidden; }
.points { flex: 0 1 auto; min-width: 0; display: flex; gap: 22px; padding-top: 2px; }
.group { min-width: 0; }
.group + .group { border-left: 2px solid #5A5A5A; padding-left: 20px; }
.group h4 { font-family: var(--mono); font-size: 18px; line-height: 22px; font-weight: 400; color: var(--pink); text-transform: uppercase; letter-spacing: 0.04em; }
.group.nice h4 { color: var(--mute); }
.group ul { list-style: none; display: grid; grid-auto-flow: column; grid-template-rows: repeat(4, auto); column-gap: 22px; }
.group li { font-size: 21px; line-height: 26px; max-width: 520px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.group li .box { display: inline-block; width: 26px; font-family: var(--mono); font-weight: 700; }
.group li.done { color: var(--mute); }
.group li.done .box { color: var(--pink); }
.group.nice li { color: var(--mute); }

.tray { flex: none; margin-left: auto; display: flex; gap: 10px; }
.cell { position: relative; display: grid; grid-template-columns: auto auto; column-gap: 10px; }
.cell .cap { grid-column: 1; display: flex; justify-content: space-between; align-items: baseline; gap: 8px; height: 22px; width: 192px; }
.cell .slot { font-family: var(--mono); font-size: 16px; text-transform: uppercase; letter-spacing: 0.02em; color: var(--mute); white-space: nowrap; }
.cell .score { font-family: var(--mono); font-size: 20px; font-weight: 700; }
.cell .mini { grid-column: 1; grid-row: 2; width: 192px; height: 108px; outline: 2px solid #6A6A6A; background: #000; position: relative; }
.cell.current .mini { outline-color: var(--paper); }
.cell.current .slot { color: var(--paper); }
.cell.composed .mini { outline-color: var(--pink); }
.cell.composed .slot { color: var(--pink); }
.cell .go { position: absolute; inset: 0; z-index: 2; }
.cell .go:focus-visible { outline: 3px solid var(--warn); }
.cell .side { grid-column: 2; grid-row: 1 / 3; width: 236px; display: flex; flex-direction: column; justify-content: space-between; }
.cell .side .headline { font-size: 22px; line-height: 25px; font-weight: 600; max-height: 50px; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.cell .side .hint { font-size: 18px; line-height: 21px; color: var(--paper); }
.cell .side .left { font-family: var(--mono); font-size: 20px; color: var(--pink); }

/* ---------------------------------------------------------------- typing box, help, messages */
.typebox { position: absolute; left: 360px; width: 1200px; bottom: 176px; background: rgba(22, 22, 22, 0.97); border: 3px solid var(--pink); padding: 14px 18px; pointer-events: auto; }
.typebox label { display: block; font-family: var(--mono); font-size: 18px; color: var(--mute); margin-bottom: 8px; }
.typebox input { width: 100%; font: inherit; font-size: 30px; color: #111; background: var(--paper); border: 0; padding: 8px 12px; outline: none; pointer-events: auto; }
.typebox .note { font-size: 18px; color: var(--warn); margin-top: 6px; min-height: 21px; }

.help { position: absolute; left: 460px; top: 150px; width: 1000px; background: rgba(22, 22, 22, 0.97); border: 3px solid var(--pink); padding: 28px 36px; }
.help h3 { font-size: 34px; font-weight: 600; margin-bottom: 16px; }
.help dl { display: grid; grid-template-columns: 300px 1fr; row-gap: 6px; font-size: 25px; line-height: 31px; }
.help dt { font-family: var(--mono); color: var(--pink); }
.help .note { margin-top: 16px; font-size: 20px; line-height: 25px; color: var(--mute); }

.fatal { position: absolute; left: 360px; top: 380px; width: 1200px; background: #D7263D; color: #fff; border: 4px solid #fff; padding: 32px 40px; font-size: 34px; line-height: 1.3; font-weight: 600; }
.fatal small { display: block; font-size: 24px; font-weight: 400; margin-top: 12px; }
`;
