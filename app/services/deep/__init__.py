"""M1.5 deep GitHub ingestion (architecture v5): commits, phase 1.

* ``rate_budget``  - dynamic per-token budget, pacing and pause decisions
* ``github_api``   - deep GitHub requests through the budget, typed errors
* ``selection``    - eligibility inventory and repository selection
* ``commits``      - commit discovery, details, coverage intervals
* ``coverage``     - coverage questions answered from stored records
* ``service``      - one deep job slice over the selected repositories
"""
