# Dataset and evaluator compatibility

`/datasets` retains its existing API name and stores versioned **benchmarks** (cases,
input/reference fields, and standard evaluator assignments). `/evaluation-datasets`
stores reusable **datasets** grouping those benchmark versions.

The catalog adapts both embedded `evaluation_config` and older `target-configs`
records belonging to active targets. Reading never rewrites these records or reports.
Legacy dataset IDs remain `dataset-<target-id>`. Saving a selection promotes that
reference into the reusable collection, retaining the benchmark versions.

Two execution contracts remain distinct:

- `execution_mode: legacy`: Standard evaluation, including Agents and older LLM
  evaluations. Each benchmark inherits **all** its pinned scorers; legacy shared
  selections are preserved. The response exposes `benchmarks[].evaluators` for
  display. Edit assignments in Benchmark library and publish a new version.
- `execution_mode: guardrail` (default for existing dataset requests): direct Scan
  classification, with one pinned Git classifier and label mapping per benchmark.
  These classifiers return TP/FP/TN/FN. Standard scoring engines are not silently
  converted into Scan classifiers.

## Restore dependencies hidden by an earlier cleanup

From the API environment, with its normal storage configuration:

```sh
PYTHONPATH=src python scripts/restore_evaluation_dependencies.py --project individual
PYTHONPATH=src python scripts/restore_evaluation_dependencies.py --project individual --apply
```

The first command prints a dry-run plan. The second clears archive flags only for
benchmarks, evaluators and environments referenced by active evaluations. It does
not recreate resources, overwrite versions, unarchive old evaluations, or change
historical reports. Applying twice makes no additional changes. If a referenced
record is missing, inspection fails before any restore is applied.
