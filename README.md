# LST-DT

Long–short-term transportation digital twin: a configured microscopic traffic
simulation framework that couples adaptive short-term control with longer-term
transport planning. Each long-term option can be evaluated with the short-term
controller that would operate the resulting infrastructure. Implemented with
Eclipse SUMO and its Python libsumo bindings.

## Contents and scope

- `src/lstdt/studies/`: shared simulator, candidate prediction and control,
  demand, planning, construction scheduling, LLM handoffs and reporting.
- `scripts/study.py`: one command-line entry point (also `lstdt-study` after
  an editable install).
- `configs/studies/`, `data/processed/`: current runnable study configurations
  and their required input bundles (see [data provenance](data/README.md)).
- `tests/`: focused offline tests for the included implementation.

The five comparison groups are fixed signal timing, native SUMO actuated control,
short-term simulation control only, long-term planning only, and coupled
planning/control. Planning groups receive the same review opportunities and
common constraints. Paired actual demand is shared; forecasts use only past
observations. Traffic resets between episodes, while committed infrastructure
and construction progress persist.

| Configuration | Purpose |
| --- | --- |
| `case_a.json` | Reusable capacity-pressure case; newly sampled worlds, not an exact replay of the historical Case A population. |
| `case_b.json` | Persistent spatial demand shift. |
| `case_c.engineering.json` | Short functional corridor/carbon study; manual or API-backed LLM planning handoffs. Not the historical paper result. |
| `case_d.json` | Construction scheduling with matched crew capacity and work requirement; LLM planning handoffs. |
| `case_b.draft.json`, `case_c.draft.json` | Draft/test fixtures only; `run` rejects draft configurations. |

This release provides the shared current implementation and input assets, not
the frozen historical workspaces, historical LLM responses, submitted manuscript,
or all supporting evidence. A new run may differ from the paper's original
archived runs; no claim of exact numerical reproduction of those results is made.
The current implementation includes changes after the original A/B experiments.

## Setup

Linux is required for the exact-state forked forecasting implementation
(`multiprocessing` fork and process locking). Install Eclipse SUMO and its matching
tools/Python bindings. See https://sumo.dlr.de/docs/Installing/index.html.
The development environment recorded SUMO 1.27.1 (TraCI protocol 22) and Python
3.11.5 for orchestration. Make `sumo`, `netconvert` and the matching libsumo
available. For the checked-out Ubuntu setup:

```sh
export SUMO_HOME=/usr/share/sumo
export PYTHONPATH="$SUMO_HOME/tools${PYTHONPATH:+:$PYTHONPATH}"
sumo --version
netconvert --version
/usr/bin/python3 -c "import libsumo, numpy; print(libsumo.getVersion(), numpy.__version__)"
python3 -c "import numpy, matplotlib; print(numpy.__version__, matplotlib.__version__)"
```

The configuration key `execution.python` names the interpreter used for SUMO
workers. Existing configurations use `/usr/bin/python3`, matching the development
host's system Python 3.10.12 with working libsumo and NumPy 2.2.6. The orchestrator
uses Python 3.11.5 with NumPy 1.24.3 and Matplotlib 3.7.2. A separate worker interpreter
can avoid mismatched native libraries in a Conda environment. Edit the copied
configuration's `execution.python` if your compatible interpreter lives elsewhere;
use an empty string to reuse the orchestrator (only if its libsumo import works).
The worker must have the matching bindings and NumPy. For a new run the selected
Python path and source/asset hashes are frozen at preparation.

To install the orchestrator into a Python 3.11+ environment:

```sh
python3 -m pip install -e .
```

You can also use `python3 scripts/study.py` without installation when dependencies
are already available. The pinned SUMO release is important for scientific
comparability; another version may change the simulation.

## Offline check

From the repository root, use a fresh output directory **outside** the checkout.

```sh
python3 scripts/study.py check configs/studies/case_a.json
RUN=$(mktemp -d /tmp/lstdt-case-a-XXXXXX)
python3 scripts/study.py prepare configs/studies/case_a.json --output "$RUN"
python3 scripts/study.py smoke configs/studies/case_a.json --output "$RUN" --seconds 60
python3 scripts/study.py status configs/studies/case_a.json --output "$RUN"
```

`check` validates the config and associated assets. `prepare` copies the
bundle and freezes source/input/config hashes, version and paired request
seeds. `smoke` is an engineering preflight across network/controller pairs, not
a scientific comparison. These steps require no model provider or secret.

For the focused offline regression tests:

```sh
PYTHONPATH="$PWD/src:$SUMO_HOME/tools" python3 -m unittest discover -s tests -v
```

The historical frozen-Case-A parity test is skipped explicitly because the
legacy implementation and archived workspaces are not included. Test fixtures
that simulate LLM responses are engineering fixtures only.

## Run a configured study

After preparation, full simulation can be computationally expensive:

```sh
python3 scripts/study.py run configs/studies/case_a.json --output "$RUN"
python3 scripts/study.py status configs/studies/case_a.json --output "$RUN"
python3 scripts/study.py report configs/studies/case_a.json --output "$RUN"
```

For another configuration choose a fresh external output directory and repeat
check/prepare/smoke/run/report. Interrupted runs reuse verified jobs; use the
same config, unchanged source tree at the original location and input assets to
resume. Report checks include pairing, trip accounting and planning decisions.
For long-term LLM planning cases the run pauses at a review rather than silently
choosing alternatives; only continue with legitimate evidence-based proposal
and selection files, never test fixture answers.

## Optional LLM planning

Case C and D support the manual evidence → proposal → forecast → selection
handoff. The run writes `awaiting_llm.json` and a review evidence packet. A
proposal JSON includes review evidence hash, author, reasoning and options;
construction options specify permitted work windows and crews, and network
options require validated assets. A selection JSON includes forecast hash,
author, chosen evaluated option and rationale. The runner checks hashes,
admission constraints and submissions before advancing. See
`src/lstdt/studies/llm.py`, `design.py` and `llm_api.py` for exact contracts.

```sh
python3 scripts/study.py submit-proposal configs/studies/case_d.json \
  --output "$RUN_D" --review REVIEW_ID --submission /path/to/proposal.json
python3 scripts/study.py run configs/studies/case_d.json --output "$RUN_D"
python3 scripts/study.py submit-selection configs/studies/case_d.json \
  --output "$RUN_D" --review REVIEW_ID --submission /path/to/selection.json
```

Here `RUN_D` denotes a prepared Case D run and `REVIEW_ID` is taken from that
run's current awaiting file. Use a new run for any changed settings.
The optional Chat Completions JSON-object bridge uses
`configs/llm/chat_completion.example.json`; copy that file outside the
repository, configure the actual endpoint and model ID, and supply the named
credential `LSTDT_LLM_API_KEY` via your usual environment/secret mechanism.
Never embed a key in tracked configuration. The adapter has no hidden retries
or model fallback; a live request can incur provider charges. Review exactly
what would be transmitted with the `--preview` flag first:

```sh
python3 scripts/study.py llm-step configs/studies/case_d.json \
  --output "$RUN_D" --llm-config /path/to/provider.json --preview
```

To make a live call, deliberately omit `--preview` after approving the evidence
and provider settings. To automate multiple handoffs, use `run` with
`--llm-config /path/to/provider.json --max-llm-calls N`. Offline tests and
preflight do not establish live-provider compatibility or scientific planning
quality. This runner is a simulation tool; it is not connected to physical
traffic infrastructure.

## Data and software rights

Road network attribution: © OpenStreetMap contributors (ODbL), see
[data/README.md](data/README.md) and https://www.openstreetmap.org/copyright.
The project's code licensing terms are not specified in this staged release.
