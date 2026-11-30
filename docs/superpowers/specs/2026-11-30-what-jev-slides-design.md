# What Jev is: chip and breadboard slides (short design)

## Intent
After "Why Jev" (money in, automation missing), say what Jev is and what it is built for, in Hendrik's
own picture: a decision opened up is wiring, with Jev as one judgment chip among plain logic gates.
The idea of decisions as wiring comes from Allie Laabs' post "Don't Call It a Decision Model"
(TypeSafe blog); the example and the drawing are Hendrik's own, not hers.

## Slides
1. **what-jev** (after "map", opening stop 2): "Jev Makes Judgments. Code Makes Decisions."
   A breadboard in the deck's 8-bit style. Inputs on the left ("what I just said", "slide shown 4 s
   ago"); a pink IC labelled JEV with pins answers "started on the next slide?" 0.93; ink logic gates in
   code (">= 0.7 on 2 ticks", "> 3 s", AND) lead to the output "show slide". The example is this deck,
   which the room saw on the hook slide. Three short lines: what it is (a System One model: small fuzzy
   judgments, as probabilities), built for (the questions inside automation code cannot answer exactly,
   on every event), not (the whole decision, or a text writer). The wires light up in steps.
2. **parts** (after "primitives", once Noul, Choice and Score are known): "The Parts Bin"
   A parts sheet of six symbols, each a chip plus gates: Gate (Noul >= threshold), Switch (Choice to a
   route), Sorter (Score, sort in code), Splitter (one fuzzy question into small ones, joined with
   AND/OR), Chain (an answer feeds the next question), Fan-out (ask now, read later). The seven example
   slides that follow each name the symbol they use; their content is unchanged.

## Also (my call, easy to undo)
- Map stop 2 becomes "What Jev is" with the hint "a judgment chip, logic in code".
- The paradigm slide title "An LLM Writes. Jev Decides." becomes "An LLM Writes. Jev Judges.", so the
  talk says judgments versus decisions the same way everywhere.

## Approaches
- A (picked): chip and breadboard, drawn as inline SVG in tools/build_slides.py like the money chart.
- B: the road from the map, with gates as junctions. Consistent, but weak for AND and thresholds.
- C: a plain flowchart. Clearest, least personality.

## Constraints
No examples copied from the blog post. Speaker notes credit the wiring idea to Allie Laabs. talk.json,
rehearsal.json and the slide-count tests are updated with the new slides.
