# Why Jev: two opening slides (short design)

## Intent
Open the talk with the reason Jev exists, after Diogo Almeida's "Where is all the automation?" talk,
with Hendrik's view on top: a lot of money has gone into AI, the economy has not moved yet, so something
is missing, and that something is automation. The existing "why" slide (speed, price, typed) then
answers it: Jev is judgment that is cheap and fast enough to sit inside automated code.

## Slides (between "hook" and "why", section Opening)
1. **money**: "A Trillion Dollars In. Growth Flat." Cumulative private AI funding (US and world,
   2013 to 2025) on top, annual real GDP growth (US and world) below, same years on one axis. The 2020
   dip is labelled as COVID so nobody reads it as the story.
2. **automation**: "Where Is All The Automation?" Chat versus API from the Anthropic Economic Index
   (chat: half of conversations are learning, iterating or checking; API: 83% straight delegation),
   next to two numbers: 2.1% of US work hours saved, and 6% of new n8n workflows with an LLM node.
   Line: the automation runs on code, and AI is barely in it.
3. **why** (exists): label becomes "Why Jev"; content unchanged.

## Approaches
- A (picked): redraw the charts as inline SVG in the deck's style (ink and pink, mono labels, lines
  that draw in) from `economic-evidence/chart-data.csv` and `automation/automation-data.csv`.
- B: paste the existing PNGs. Fast, but their teal and serif style clashes with the deck.
- C: dithered chart images. On brand, but small numbers become unreadable.

## Constraints
- Numbers come from the CSVs as they are; rounding only for display. Caveats go in the speaker notes:
  private funding excludes Big Tech spending; the n8n count cannot see models called through code or
  HTTP; the Anthropic data does not observe what happened after the answer.
- Diogo is credited by name for the question in the notes; no quotes from his talks (not available).

## Left to the builder
Exact chart sizes, colours per series, animation timing, speaker-note wording.
