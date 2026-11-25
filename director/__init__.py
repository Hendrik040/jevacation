"""The director: a small local server that listens to a talk and lets Jev pick the slide.

The browser sends a live transcript. On every tick the director asks Jev one set of
typed questions about the last few seconds of speech, in a single request, and plain
code (`director.rules`) decides whether the slide changes. See the README.
"""

__version__ = "0.1.0"
