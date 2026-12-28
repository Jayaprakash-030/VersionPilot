"""Load the scoring settings and turn component scores into a health score and risk label.

The settings live in a small YAML file (config/scoring_v1.yaml): a version
name, the weights for the activity, dependency and security scores, and which
version gaps count as "outdated". Used by the V1 pipeline, the local-folder
scan and the scoring agent node. Main entry points: load_scoring_config,
compute_health_score and risk_level_from_score.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet

from .models import ScoreBreakdown


@dataclass(frozen=True)
class ScoringConfig:
    """The scoring settings read from the YAML config file.

    Attributes:
        version: Name of this config, for example "scoring_v1"; stored in reports.
        weights: How much each component counts, keyed "activity",
            "dependency" and "security"; the three must add up to 1.0.
        include_gap_levels: Which version gaps make a dependency "outdated",
            any of "major", "minor" and "patch" (default: only "major").
    """
    version: str
    weights: Dict[str, float]
    include_gap_levels: FrozenSet[str]


def _parse_simple_yaml(path: Path) -> ScoringConfig:
    """Read the scoring YAML file line by line and check it is valid.

    This is a tiny hand-written reader, not a full YAML parser. It understands
    only a top-level ``version:`` line, a ``weights:`` block with two-space
    indented ``name: number`` lines, and a ``freshness_policy:`` block whose
    ``include_gap_levels`` is a one-line list like ["major", "minor"].

    Raises:
        ValueError: If the version is missing, the weights are not exactly
            activity, dependency and security, they do not add up to 1.0, or
            the gap levels are not a list drawn from major, minor and patch.
    """
    version = ""
    weights: Dict[str, float] = {}
    include_gap_levels: set[str] = {"major"}
    in_weights = False
    in_freshness_policy = False

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip()
        if not line or line.strip().startswith("#"):
            continue

        if line.startswith("version:"):
            version = line.split(":", 1)[1].strip()
            continue

        if line.startswith("weights:"):
            in_weights = True
            in_freshness_policy = False
            continue

        if line.startswith("freshness_policy:"):
            in_freshness_policy = True
            in_weights = False
            continue

        if in_weights and line.startswith("  ") and ":" in line:
            key, value = line.strip().split(":", 1)
            weights[key.strip()] = float(value.strip())
            continue

        if in_freshness_policy and line.startswith("  include_gap_levels:"):
            _, raw_value = line.strip().split(":", 1)
            raw_value = raw_value.strip()
            try:
                parsed = ast.literal_eval(raw_value)
            except (ValueError, SyntaxError) as exc:
                raise ValueError("freshness_policy.include_gap_levels must be a list literal") from exc

            if not isinstance(parsed, list) or not all(isinstance(v, str) for v in parsed):
                raise ValueError("freshness_policy.include_gap_levels must be a list of strings")

            include_gap_levels = {v.strip().lower() for v in parsed if v.strip()}

    if not version:
        raise ValueError("Missing 'version' in scoring config")

    required = {"activity", "dependency", "security"}
    if set(weights.keys()) != required:
        raise ValueError("Weights must include exactly: activity, dependency, security")

    total = sum(weights.values())
    if abs(total - 1.0) > 1e-9:
        raise ValueError("Weights must sum to 1.0")

    allowed_levels = {"major", "minor", "patch"}
    if not include_gap_levels.issubset(allowed_levels):
        raise ValueError("include_gap_levels must be subset of: major, minor, patch")

    return ScoringConfig(
        version=version,
        weights=weights,
        include_gap_levels=frozenset(include_gap_levels),
    )


def _resolve_config_path(config_path: str) -> Path:
    """Find the config file so the tool works from any folder or after a pip install.

    It tries, in order: the path as given (or any absolute path, even if
    missing); the same relative path inside the repo checkout; and, for paths
    under "config/", the copy bundled inside the installed package
    (versionpilot._config). If none exists, it returns the path unchanged, and reading
    it later raises FileNotFoundError.
    """
    path = Path(config_path)
    if path.exists() or path.is_absolute():
        return path

    # Running from a repo checkout but from another working directory.
    repo_copy = Path(__file__).resolve().parents[2] / path
    if repo_copy.exists():
        return repo_copy

    # Installed with pip: the repo's config/ folder ships as versionpilot/_config.
    if path.parent == Path("config"):
        try:
            from importlib.resources import files

            bundled = files("versionpilot._config") / path.name
            if bundled.is_file():
                return Path(str(bundled))
        except ModuleNotFoundError:
            pass

    return path


def load_scoring_config(config_path: str = "config/scoring_v1.yaml") -> ScoringConfig:
    """Find, read and validate the scoring config file.

    Args:
        config_path: Path to the YAML file; relative paths are looked up as
            described in _resolve_config_path.

    Returns:
        The validated ScoringConfig.

    Raises:
        ValueError: If the file content is invalid.
        FileNotFoundError: If the file cannot be found anywhere.
    """
    return _parse_simple_yaml(_resolve_config_path(config_path))


def compute_health_score(
    activity_score: float,
    dependency_score: float,
    security_score: float,
    config: ScoringConfig,
) -> tuple[float, ScoreBreakdown]:
    """Combine the three component scores into one weighted health score.

    The health score is activity x weight + dependency x weight + security x
    weight, rounded to 2 decimals. With the default weights (0.30, 0.40, 0.30)
    dependencies count the most.

    Args:
        activity_score: Activity component, 0 to 100.
        dependency_score: Dependency freshness component, 0 to 100.
        security_score: Security component, 0 to 100.
        config: The scoring config that supplies the weights.

    Returns:
        A pair: the health score (0 to 100) and a ScoreBreakdown of the inputs.

    Raises:
        ValueError: If any component score is outside 0 to 100.
    """
    for value in (activity_score, dependency_score, security_score):
        if not 0 <= value <= 100:
            raise ValueError("All component scores must be in [0, 100]")

    weights = config.weights
    health_score = (
        activity_score * weights["activity"]
        + dependency_score * weights["dependency"]
        + security_score * weights["security"]
    )

    return round(health_score, 2), ScoreBreakdown(
        activity_score=activity_score,
        dependency_score=dependency_score,
        security_score=security_score,
    )


def risk_level_from_score(score: float) -> str:
    """Turn a health score into a risk label: 75 or more is "Low", 50 or more is "Medium", below 50 is "High"."""
    if score >= 75:
        return "Low"
    if score >= 50:
        return "Medium"
    return "High"
