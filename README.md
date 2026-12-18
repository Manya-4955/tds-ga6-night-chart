# TDS GA6: the chart without a CSV

An AI agent, run on the student's laptop, that watches the GA6 page for the chart question and, when it opens,
opens the chart in headless Chromium, extracts every date's exact revenue (LLM + browser tools), publishes
`report.json`, `README.md` and `extract.txt` here at one commit, and submits the commit permalink.
