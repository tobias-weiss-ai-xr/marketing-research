# Seminar Guide — Using This Corpus in "Advanced Issues in Marketing and Sales"

> A 12-session map for Prof. Haas's seminar. Each session lists the corpus
> entry point, the one command to run, and the deliverable. Adapt freely.

| Session | Topic | Corpus entry point | Run | Deliverable |
|---|---|---|---|---|
| 1 | Orientation: what is the corpus? | [FOR_STUDENTS.md](../../FOR_STUDENTS.md) | `python3 tools/topic_planner.py --top 10` | 1-page "how I will use this" note |
| 2 | AI & Marketing overview | [literature_review.md](../research/literature_review.md) | `python3 tools/brief_generator.py "generative AI marketing" --papers 8` | briefing + 5 papers |
| 3 | Trends & bursts | [trends.md](../research/trends.md) | `python3 tools/trend_scanner.py --months 12` | burst table + interpretation |
| 4 | Research gaps | [gaps_deep_dive.md](../../paper/gaps_deep_dive.md) | `python3 tools/landscape_analyzer.py --json` | gap memo |
| 5 | Consumer behavior / CX | starter reading list | browser filter `consumer-behavior` + `review` | evidence table |
| 6 | Brand strategy | starter reading list | `python3 tools/brief_generator.py "brand equity loyalty"` | 1-page briefing |
| 7 | Analytics & attribution | starter reading list | notebook `notebooks/01_explore_corpus.ipynb` | 3 charts |
| 8 | Privacy & cookieless | starter reading list | browser filter `privacy-data` | mini-review |
| 9 | B2B & value-based selling (Haas track) | [haas_b2b_track.md](haas_b2b_track.md) | vignettes H1–H3 | vignette ratings |
| 10 | Social media / creators | starter reading list | `python3 tools/brief_generator.py "influencer marketing"` | briefing |
| 11 | Data lens (corpus as dataset) | [assignments.md](assignments.md) Task 5 | `notebooks/02_gaps_and_topics.ipynb` | notebook + 3 tables |
| 12 | Student pitches | [assignments.md](assignments.md) | pipeline run (Task 4) | gap memo + reproducibility note |

## Suggested grading
Use the rubric in [assignments.md](assignments.md). Add 10% for "used a corpus tool and documented the command".

## Quality filter
For coursework, prefer the curated [starter reading list](starter_reading_list.md) and `--quality` export:
```bash
python3 scripts/export_bibtex.py --quality --category b2b --out docs/students/b2b.bib
```
