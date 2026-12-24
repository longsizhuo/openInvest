"""Describe repository jobs and their recommended Colab runtimes."""

from dataclasses import dataclass, replace
from pathlib import PurePosixPath

SCRIPT_ROOTS = ("scripts", "experiments")


@dataclass(frozen=True)
class ColabJobSpec:
    """A repository entry point and its runtime and dependency defaults."""

    name: str
    category: str
    script_or_module: str
    is_cli_cmd: bool
    default_gpu: str | None
    default_high_mem: bool
    dependency_profile: str
    description: str


_JOBS = {
    spec.name: spec
    for spec in (
        ColabJobSpec(
            "oss-price-benchmark", "models", "scripts/research/oss_price_benchmark.py",
            False, "L4", False, "research-models", "Benchmark open price models against a frozen dataset.",
        ),
        ColabJobSpec(
            "oss-price-benchmark-expanded", "models", "scripts/research/oss_price_benchmark_expanded.py",
            False, "L4", False, "research-models", "Benchmark open price models across expanded multi-market symbols.",
        ),
        ColabJobSpec(
            "finbert-news-replay", "models", "scripts/research/finbert_news_replay.py",
            False, "L4", False, "finbert", "Replay news sentiment with FinBERT.",
        ),
        ColabJobSpec(
            "chronos-cache-warm", "models", "openinvest research-cache warm",
            True, "L4", False, "research-models", "Warm the research forecast cache.",
        ),
        ColabJobSpec(
            "dspy-trainset", "training", "scripts/research/build_dspy_trainset_v5.py",
            False, None, True, "base", "Build a DSPy training dataset.",
        ),
        ColabJobSpec(
            "dspy-regret-opt", "training", "scripts/research/rl_optimize_regret.py",
            False, None, True, "dspy", "Optimize against regret metrics.",
        ),
        ColabJobSpec(
            "dspy-prompt-opt", "training", "scripts/research/rl_optimize_prompts_v5.py",
            False, None, True, "dspy", "Optimize DSPy prompts.",
        ),
        ColabJobSpec(
            "dspy-eval", "training", "scripts/research/rl_eval_signature_v52.py",
            False, None, True, "dspy", "Evaluate the DSPy signature.",
        ),
        ColabJobSpec(
            "oracle-redesign", "experiments", "experiments/oracle_redesign/run_oracle_redesign.py",
            False, None, True, "base", "Run the committee redesign experiment.",
        ),
        ColabJobSpec(
            "regret-sweep", "validation", "scripts/research/sweep_runner.py",
            False, None, True, "base", "Sweep regret model parameters.",
        ),
        ColabJobSpec(
            "regret-scoring", "validation", "scripts/research/regret_scoring.py",
            False, None, True, "base", "Score sealed committee regret trajectories offline.",
        ),
        ColabJobSpec(
            "full-validation", "validation", "scripts/research/full_validation.py",
            False, None, True, "base", "Run full research validation.",
        ),
        ColabJobSpec(
            "path-calibration", "validation", "scripts/research/fit_path_calibration.py",
            False, None, True, "base", "Fit the path calibration model.",
        ),
        ColabJobSpec(
            "event-attribution", "validation", "scripts/research/analyze_news_attribution.py",
            False, None, False, "base", "Analyze news event attribution.",
        ),
        ColabJobSpec(
            "custom", "custom", "", False, None, False, "base",
            "Run a Python script under scripts/ or experiments/.",
        ),
    )
}


def resolve_job(job_name: str, script_path: str | None = None) -> ColabJobSpec:
    """Resolve a registered job or validate the relative path of a custom script."""
    if job_name not in _JOBS:
        raise ValueError(f"Unknown Colab job {job_name!r}. Use list-jobs to see available jobs.")
    spec = _JOBS[job_name]
    if job_name != "custom":
        if script_path is not None:
            raise ValueError("--script is only valid with the custom job.")
        return spec

    if not script_path:
        raise ValueError("The custom job requires --script.")
    path = PurePosixPath(script_path)
    if (
        len(path.parts) < 2
        or path.parts[0] not in SCRIPT_ROOTS
        or ".." in path.parts
        or path.suffix != ".py"
        or path.as_posix() != script_path
        or "\\" in script_path
        or ":" in script_path
        or not script_path.isprintable()
    ):
        raise ValueError("--script must be a normalized relative .py path under scripts/ or experiments/.")
    return replace(spec, script_or_module=path.as_posix())


def list_jobs() -> list[ColabJobSpec]:
    """Return the registered jobs in display order."""
    return list(_JOBS.values())
