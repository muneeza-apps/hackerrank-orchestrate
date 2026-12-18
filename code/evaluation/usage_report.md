# Usage report

Final full-dataset run that produced the submitted `output.csv`
(500 scored requests, `python3 code/main.py`):

| Item | Value |
|---|---|
| Model providers | none (deterministic Python agent; no model API calls in the scored run) |
| Models | none |
| Model calls | 0 |
| Input tokens | 0 |
| Output tokens | 0 |
| Total tokens | 0 |
| Average tokens per request | 0 |
| Estimated total cost | $0.00 |
| Estimated cost per request | $0.00 |

The agent recomputes every metric from the supplied SQLite/CSV evidence
with deterministic retrieval and constrained allocation, so the scored run
is fully reproducible offline with no token usage or nondeterminism.
Creative-placement matches that require viewing an image or video window
were inspected during development and are recorded, with citations, in
`code/creative_matches.json`; applying them at run time is a table lookup,
not a model call. Development-time coding assistance is documented in
`log.txt` / `chat_transcript.zip` and is not part of the scored run's
usage.
