# AGENTS.md

## Cursor Cloud specific instructions

This is a Python scientific optimization project for an Integrated Energy System (IES) — combined cooling, heating, hydrogen, and power (CCHP) station decision-making.

### Running the application

All scripts must be run from the repository root (`/workspace`) using `python3`:

| Script | Purpose |
|---|---|
| `python3 optimization_24h.py` | Day-ahead (24h) optimization |
| `python3 optimization_4h.py` | Intra-day (4h) optimization |
| `python3 optimization_24+4h.py` | Combined 24h+4h MPC rolling optimization |
| `python3 optimization_dataplatform.py` | Data-platform integrated mode (requires external data in `data_platform/`) |

The first three scripts work with local sample data in `Input/` and `Config/config.json`. The data-platform script requires external data files not included in the repo.

### Key dependencies

- **Gurobi** (`gurobipy`) is the core optimization solver. The pip package bundles a **restricted (non-production) license** that expires 2027-11-29. This works in cloud VMs without any separate license file — no `gurobi.lic` or license server is needed. The sample models in this repo are small enough (< 2000 variables/constraints) to fit within the restricted license limits. If models grow beyond those limits, a full Gurobi license would be required.
- The pinned versions in `requirements.txt` are incompatible with Python 3.12. Install without version pins: `pip install pandas numpy matplotlib gurobipy PuLP requests xlrd xlwt`.
- `xlrd` v2.x only supports `.xlsx`; the codebase uses `.xls` files which are read via `xlrd` v2's limited `.xls` support. This works for the sample data.

### Linting

No project-level linter config exists. Use `flake8 --max-line-length=200` for style checks. The existing codebase has many style warnings — these are pre-existing.

### Important notes

- Output files are written to `Output/` directory.
- Log files are written to `my_test_log/` directory.
- The `optimization_24+4h.py` script depends on the 24h output (`Output/dict_opt_plot_24h.xls`), so run `optimization_24h.py` first before running `optimization_24+4h.py`.
- There are no automated tests in this repository.
