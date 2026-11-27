/**
 * Realistic director messages for the stage page tests.
 *
 * They are built by the REAL protocol module (director/protocol.py), called once through the
 * project's Python, so a test can never drift from the contract by hand-writing a message.
 * The deck is the repository's real outline (36 slides) with a few talking points added, and the
 * small block library from tests/helpers.py for the composed slide.
 */
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";

export const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");

const PYTHON = String.raw`
import json
from director import protocol
from director.composer import render_offer
from director.rules import offer_title
from director.types import ComposedOffer, Decision, Deck, Slide, TalkingPoint, TickRecord, TrayItem
from tests.helpers import answers, make_deck, make_settings

outline = json.load(open("deck/slides.json", encoding="utf-8"))["slides"]
POINTS = {
    "hook": (
        TalkingPoint("hook.live", "The slides are being picked live by Jev while I talk."),
        TalkingPoint("hook.code", "Plain code changes the slide, not a model."),
        TalkingPoint("hook.window", "The window shows what Jev heard and answered.", must=False),
    ),
    "why": (
        TalkingPoint("why.cost", "A decision model answers in milliseconds for a fraction of a cent."),
        TalkingPoint("why.unicode", "Ünïcödé pöint with a very long text that has to be cut somewhere before it runs off the panel at the bottom."),
    ),
}
slides = tuple(
    Slide(s["id"], i, s["title"], s["section"], "the topic of " + s["title"], POINTS.get(s["id"], ()), listen=s["id"] != "cover")
    for i, s in enumerate(outline)
)
small = make_deck()
deck = Deck(slides=slides, blocks=small.blocks, headlines=small.headlines, layouts=small.layouts,
            vocabulary=("Jev", "Noul", "TypeSafe"), fixes={"jeff": "Jev"})
settings = make_settings()
ids = [s.id for s in slides]

def record(n, on, mode, said, decision, tray, simulated=False, latency=112.4, tokens=1204, error="", questions=31):
    return TickRecord(n=n, t=10.0 + n, mode=mode, on_screen=on, state={"just_said": said},
                      question_keys=tuple("q%d" % i for i in range(questions)), answers={}, decision=decision,
                      tray=tuple(tray), latency_ms=latency, input_tokens=tokens, simulated=simulated, error=error)

def started(**top):
    values = {i: 0.02 for i in ids if i not in ("cover", "hook")}
    values.update({k.replace("_", "-"): v for k, v in top.items()})
    return values

out = {}
for name, simulated in (("hello", False), ("hello_simulated", True)):
    out[name] = protocol.hello(deck=deck, settings=settings, on_screen="cover", mode="talk", paused=False,
                               simulated=simulated, model="jev-latest", instance="run-one")
out["hello_on_map"] = protocol.hello(deck=deck, settings=settings, on_screen="map", mode="qa", paused=True,
                                     simulated=False, model="jev-latest", instance="run-one")
out["show_cover"] = protocol.show(slide="cover", cause="sync", t=1.0)
out["show_why"] = protocol.show(slide="why", cause="rule", t=12.0, rule="next_started", reason="The next slide was started on 2 ticks in a row.")
out["show_hook"] = protocol.show(slide="hook", cause="rule", t=9.0, rule="handoff", reason="The presenter handed off to the next slide.")
out["show_map"] = protocol.show(slide="map", cause="sync", t=30.0)

said = "so before anything else you should know that these slides are being picked live by Jev while I talk and nothing here is written by a model"
a = answers(still=0.31, handing_off=0.12, previewing=0.05, started=started(why=0.91, you=0.2249, map=0.12),
            covered={"hook.live": 0.8, "hook.code": 0.1, "hook.window": 0.2})
tray = [TrayItem("current", "hook", deck.slide("hook").title, 0.31), TrayItem("next", "why", deck.slide("why").title, 0.91),
        TrayItem("other", "you", deck.slide("you").title, 0.2249)]
d = Decision("advance", "next_started", "The next slide was started on 2 ticks in a row.", "why", {"next_started": 0.91})
kw = dict(deck=deck, settings=settings)
out["tick_advance"] = protocol.tick(record(7, "hook", "talk", said, d, tray), answers=a, streaks={"why": 2, "you": 0},
                                    covered={"hook.live"}, ticks=7, failed=1, input_tokens=8421, **kw)
out["tick_advance_simulated"] = protocol.tick(record(7, "hook", "talk", said, d, tray, simulated=True), answers=a,
                                              streaks={"why": 2}, covered={"hook.live"}, ticks=7, failed=1, input_tokens=8421, **kw)

a = answers(still=0.8649, handing_off=0.03, previewing=0.02, started=started(why=0.33, ex_security=0.41))
tray = [TrayItem("current", "hook", deck.slide("hook").title, 0.8649), TrayItem("next", "why", deck.slide("why").title, 0.33),
        TrayItem("other", "ex-security", deck.slide("ex-security").title, 0.41)]
d = Decision("stay", "still_on_topic", "The presenter is still on this slide's topic.", None, {"still_on_topic": 0.8649})
out["tick_stay"] = protocol.tick(record(8, "hook", "talk", "the window on the right shows what Jev heard", d, tray), answers=a,
                                 streaks={}, covered={"hook.live", "hook.code"}, ticks=8, failed=1, input_tokens=9630, **kw)

d = Decision("stay", "manual_hold", "A slide key was pressed 2.6 seconds ago.", None, {})
out["tick_hold"] = protocol.tick(record(9, "hook", "talk", "the window on the right shows what Jev heard", d, tray), answers=a,
                                 streaks={}, covered={"hook.live", "hook.code"}, hold_s=7.4, ticks=9, failed=1, input_tokens=10800, **kw)

d = Decision("stay", "no_answer", "The request to Jev timed out after 2.0 seconds.", None, {})
tray = [TrayItem("current", "hook", deck.slide("hook").title, None), TrayItem("next", "why", deck.slide("why").title, None)]
out["tick_no_answer"] = protocol.tick(record(10, "hook", "talk", "and then the network went away", d, tray, latency=None, tokens=None,
                                             error="timeout"), answers=None, streaks={}, covered={"hook.live", "hook.code"},
                                      ticks=10, failed=2, input_tokens=10800, **kw)

offer = ComposedOffer(blocks=("b-price", "b-speed"), layout="numbers", headline="h-numbers", made_at=40.0)
html = render_offer(offer, deck)
title = offer_title(deck, offer)
a = answers(still=0.2, started=started(why=0.4, map=0.35), blocks={"b-price": 0.93, "b-speed": 0.88, "b-limit": 0.2})
tray = [TrayItem("current", "why", deck.slide("why").title, 0.2), TrayItem("other", "you", deck.slide("you").title, 0.02),
        TrayItem("other", "map", deck.slide("map").title, 0.35), TrayItem("composed", "composed", title, None)]
d = Decision("offer_composed", "compose", "Two prepared blocks answer the question and no slide does.", None, {}, offer)
out["tick_qa"] = protocol.tick(record(21, "why", "qa", "what does it cost and how fast is it", d, tray), answers=a,
                               streaks={}, covered=set(), ticks=21, failed=2, input_tokens=20111, **kw)
out["composed_offer"] = protocol.composed(offer, title=title, html=html, expires_in_s=45.0)
out["composed_none"] = protocol.composed(None)
out["show_composed"] = protocol.show(slide="composed", cause="composed", t=50.0, html=html)
out["show_composed_bare"] = protocol.show(slide="composed", cause="composed", t=50.0)

a = answers(still=0.6, started=started(ex_security=0.91, speculative=0.3))
tray = [TrayItem("current", "ex-guardrails", "Guardrails", 0.6), TrayItem("next", "ex-security", "Security", 0.91),
        TrayItem("other", "speculative", "Speculative", 0.3)]
d = Decision("stay", "next_started", "The next slide was started on 1 tick of the 2 needed.", None, {})
out["tick_guardrails"] = protocol.tick(record(30, "ex-guardrails", "talk", "so that is the gate. the same idea works for security", d, tray),
                                       answers=a, streaks={"ex-security": 1}, covered=set(), ticks=30, failed=2, input_tokens=30000, **kw)

out["status_ok"] = protocol.status(state="ok", mode="talk", paused=False)
out["status_paused"] = protocol.status(state="ok", mode="talk", paused=True)
out["status_qa"] = protocol.status(state="ok", mode="qa", paused=False)
out["status_manual"] = protocol.status(state="manual", mode="talk", paused=False,
                                       detail="Jev did not answer 5 times in a row. Use the keys.", errors=5)
print(protocol.encode(out))
`;

let cache = null;

/** Every fixture message, by name. Each call returns a fresh deep copy, so a test may change what it gets. */
export function fixtures() {
  if (cache === null) {
    cache = execFileSync(path.join(REPO, ".venv/bin/python"), ["-c", PYTHON], {
      cwd: REPO,
      encoding: "utf8",
      maxBuffer: 16 * 1024 * 1024,
    });
  }
  return JSON.parse(cache);
}
