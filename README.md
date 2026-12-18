# <img src="https://flagcdn.com/w40/us.png" width="32" alt="USA flag"> HackerRank Orchestrate December 2026: Are the Campaigns Working?

Are the Campaigns Working? is a marketing budget allocation project from HackerRank Orchestrate December 2026. It reviews 500 budget requests across 30 client campaigns, checks delivery, outcome, and ad limit evidence, and recommends which ads to fund and how to split each budget. The final output contained 500 plans, with 496 funded and 4 held, and scored 24.6 out of 30 for output accuracy in the official evaluation.

## Screenshots

### Agent building the plans

![Agent run](images/agent-run.png)

### Independent evaluation

![Evaluation results](images/evaluation-results.png)

### Sample funding plan

![Sample plan](images/sample-plan.png)

## What this project does

- Reads campaign briefs, delivery and outcome data, ad limits, and secondary metric constraints from SQLite evidence files.
- Produces one funding plan per request: which ads to fund, where to run them, and how much to spend.
- Leaves unsupported spending unallocated instead of forcing the full budget out.
- Includes an evaluator that checks every plan against the campaign rules.

## Results

- 500 plans produced, one per scored request
- 496 funded, 4 held entirely
- Output CSV scored **24.6 / 30** in the official HackerRank evaluation, with allocation decisions and remaining budgets judged largely accurate

## Repository structure

- `code/main.py`: the allocation engine
- `code/creative_matches.json`: creative check lookup used during development
- `code/evaluation/`: evaluator, evaluation report, and usage report
- `output.csv`: the final 500 funding plans
- `images/`: screenshots of the agent run, evaluation, and a sample plan

## Challenge

HackerRank Orchestrate December 2026: https://github.com/interviewstreet/hackerrank-orchestrate-december26
