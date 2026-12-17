# Configuration

Every setting lives under **Settings → Career Coach**, and in YAML under `careercoach:` in your agent's
`config/langgraph-config.yaml`. The job-source API key is stored in the gitignored `secrets.yaml`.

## Your profile basics

| Setting | Key | Default | What it does |
|---|---|---|---|
| Your name | `full_name` | blank | Used on generated CVs and cover letters, to greet you in the view, and as the starting draft for your name answers when the profile has no name |
| Location | `location` | blank | City or country and any commute limits. Feeds the location check in job evaluation |
| Target roles | `target_roles` | blank | The role types you're aiming for, comma-separated. Seeds strategy and search |

## Documents

| Setting | Key | Default | What it does |
|---|---|---|---|
| Document format | `render_format` | `html` | `html` renders through the artifact plugin to a PDF. `docx` makes real Word files (needs cowork, execute_code and protoAgent 0.108.0+). `latex` is kept as an option |
| Role-packet workspace | `packet_root` | blank | The folder for role packets and the workspace starters. Blank uses this agent's own folder inside its data directory |

## Finding roles

| Setting | Key | Default | What it does |
|---|---|---|---|
| Job source | `jobs_provider` | `auto` | Which source market searches use: `auto` (JSearch on RapidAPI when a key is set, falling back to Himalayas when there is no key or JSearch fails), `jsearch`, `openwebninja` (JSearch with an OpenWeb Ninja key), `himalayas`, `hn`, `jobicy`, `weworkremotely`, `remoteok` or `remotive`. Also accepts an ordered comma-separated list (e.g. `openwebninja,himalayas,hn`) or `all` (Himalayas, HN, Jobicy, We Work Remotely and Remote OK, plus RapidAPI when keyed; excludes Remotive). Keys cannot identify their vendor: use `all,openwebninja` for an OpenWeb Ninja key. Searches and watch sweeps merge and dedupe results; source failures preserve other results, and JSearch budgeting remains active. |
| Job-source API key | `jobs_api_key` | blank | Optional key for JSearch (Google for Jobs, including LinkedIn and Indeed listings): a RapidAPI key (Job source `auto` or `jsearch`) or an OpenWeb Ninja key (Job source `openwebninja`). Stored as a secret |
| Search country | `search_country` | blank | Narrows keyless remote-board results to roles open in this country, for example `United States` |
| Locations | `locations` | blank | Where a role may be: places, plus `remote` for remote and open to the US. Blank means anywhere |
| Exclude titles with | `title_exclude` | `intern, internship, new grad` | Words or phrases that drop a title from scans |
| Max posting age (days) | `max_age_days` | `30` | Board scans skip postings older than this. `0` means any age |

## The background watch and follow-ups

| Setting | Key | Default | What it does |
|---|---|---|---|
| Background job-watch | `watch_enabled` | off | Periodically scans your watchlist and the job source and queues new matches for the digest. Never writes your board |
| Watch interval (min) | `watch_interval_min` | `180` | How often the watch scans, in minutes. The minimum is 5 |
| Keyed searches per watch pass | `watch_market_queries` | `3` | How many target roles the watch asks a keyed source (JSearch) about each pass, 1 to 10. Each pass continues where the last stopped. Free sources are asked about every role every pass |
| Keyed source monthly limit | `jobs_api_monthly_limit` | `200` | Requests a month your keyed job source's plan allows (JSearch on RapidAPI or OpenWeb Ninja). Every request the coach sends is counted. At 80% the background watch stops using the source, so the rest is kept for chat searches and the daily report; at 100% every search uses the free sources until the month resets (the 1st, UTC, or the source's own reset when it reports one). A limit the source reports wins. `0` = no limit. |
| Watch match threshold | `watch_min_score` | `65` | Only surface postings whose quick fit score is at least this, from 0 to 100. The score reads the posting: how much of its stack your profile names, the seniority in the title, the title match, and pay against your floor. The coach still runs the full evaluation |
| Per-source limits | `source_controls` | blank | Per-source market search limits: comma-separated `source:options`, where `off` skips the source, `cap=N` limits its postings per sweep and `min=N` sets its own minimum fit score (0 to 100). E.g. `himalayas:cap=40:min=80, remoteok:off`. The value is checked when set. See [Per-source limits](#per-source-limits) |
| Minimum salary | `min_salary` | `0` | Your annual pay floor, e.g. `120000`. A posted range entirely under it scores 40 at most; a role that doesn't post pay isn't penalised. `0` turns the pay part off |
| Follow-up after (days) | `followup_days` | `10` | An applied role with no change for this many days is flagged on the board as due a follow-up |

### Per-source limits

When one market source floods your inbox with off-target roles, limit that source instead of
turning market search off. `source_controls` is a comma-separated list of entries. Each entry is a
source name followed by `:`-separated options:

```
himalayas:cap=40:min=80, remoteok:off
```

| Option | What the background watch does |
|---|---|
| `off` | Doesn't search the source at all. It is also never used as the stand-in board when your keyed source fails or has no key. |
| `cap=N` | Adds at most N of the source's postings to the inbox each pass (N is 1 or more). The cap counts postings that passed your title, location and age filters and the score bar, best first. The rest aren't dropped: they're considered again on the next pass. |
| `min=N` | The source's postings must reach a quick fit score of N (0 to 100). This replaces the watch match threshold for that source only. |

Source names are the ones `jobs_provider` takes (`himalayas`, `jobicy`, `remoteok`, `jsearch`, and
so on). Sources you don't name run as before: no cap, and the watch match threshold. A blank value
changes nothing. The value is checked when you set it; if a stored value can't be read, the watch
logs it and runs every source as if the setting were blank.

## Advanced

| Setting | Key | Default | What it does |
|---|---|---|---|
| Browser fill (beta) | `browser_fill` | blank | Opt-in: a comma-separated list of ATS types the coach may fill itself (`greenhouse`, `lever`, `ashby`, `workable`). Blank turns it off. See [applying.md](applying.md) |
| Extended tools | `extended_tools` | off | Registers every older, individual tool name alongside the lean default set. See [tools.md](tools.md) |

## The fit rubric

The rubric's four weights (technical, experience, behavioral and career) aren't settings. They're live
controls the agent can retune in chat with `careercoach_tune` and `careercoach_preset`.

## Environment

`CAREERCOACH_PACKET_DIR` overrides the workspace folder. A relative path resolves under your home directory.
