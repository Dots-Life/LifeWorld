"""Scanner for discovering jobs and trials in a folder."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from harbor.models.job.config import JobConfig
from harbor.models.job.result import JobResult
from harbor.models.trial.result import TrialResult
from harbor.trial.lifecycle import TrialLifecycleRecord
from harbor.viewer.lifecycle import (
    DesktopRecordingHeartbeat,
    LifecycleIntegrityError,
    TrialLifecycleView,
    classify_trial_lifecycle,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TrialObservation:
    lifecycle: TrialLifecycleRecord
    result: TrialResult | None
    recording: DesktopRecordingHeartbeat | None
    view: TrialLifecycleView


class JobScanner:
    """Scans a folder for job and trial data."""

    def __init__(
        self,
        jobs_dir: Path,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self.jobs_dir = jobs_dir
        self._clock = clock or (lambda: datetime.now(UTC))

    def list_jobs(self) -> list[str]:
        """List all job names (directory names) in the jobs folder."""
        if not self.jobs_dir.exists():
            return []
        return sorted(
            [d.name for d in self.jobs_dir.iterdir() if d.is_dir()],
            reverse=True,  # Most recent first
        )

    def get_job_config(self, job_name: str) -> JobConfig | None:
        """Load job config from disk."""
        config_path = self.jobs_dir / job_name / "config.json"
        if not config_path.exists():
            return None
        try:
            return JobConfig.model_validate_json(config_path.read_text())
        except Exception:
            logger.warning("Failed to parse job config for %s", job_name)
            return None

    def get_job_result(self, job_name: str) -> JobResult | None:
        """Load job result from disk."""
        result_path = self.jobs_dir / job_name / "result.json"
        if not result_path.exists():
            return None
        try:
            return JobResult.model_validate_json(result_path.read_text())
        except Exception:
            logger.warning("Failed to parse job result for %s", job_name)
            return None

    def list_trials(self, job_name: str) -> list[str]:
        """List all trial names in a job folder."""
        job_dir = self.jobs_dir / job_name
        if not job_dir.exists():
            return []
        return sorted(
            [
                d.name
                for d in job_dir.iterdir()
                if d.is_dir()
                and any(
                    (d / filename).exists()
                    for filename in ("lifecycle.json", "result.json", "config.json")
                )
            ]
        )

    def get_trial_result(self, job_name: str, trial_name: str) -> TrialResult | None:
        """Load a result only after validating its structured lifecycle context."""
        return self.get_trial_observation(job_name, trial_name).result

    def get_trial_observation(
        self,
        job_name: str,
        trial_name: str,
        *,
        observed_at: datetime | None = None,
    ) -> TrialObservation:
        """Load and classify one authoritative lifecycle/event/result set."""

        trial_dir = self.jobs_dir / job_name / trial_name
        lifecycle_path = trial_dir / "lifecycle.json"
        if not lifecycle_path.is_file():
            raise LifecycleIntegrityError(
                f"{job_name}/{trial_name}: missing lifecycle.json"
            )
        try:
            lifecycle = TrialLifecycleRecord.model_validate_json(
                lifecycle_path.read_text()
            )
        except Exception as error:
            raise LifecycleIntegrityError(
                f"{job_name}/{trial_name}: invalid lifecycle.json: {error}"
            ) from error
        if lifecycle.identity.trial_name != trial_name:
            raise LifecycleIntegrityError(
                f"{job_name}/{trial_name}: lifecycle trial_name does not match directory"
            )

        result_path = trial_dir / "result.json"
        result: TrialResult | None = None
        if result_path.exists():
            if not result_path.is_file():
                raise LifecycleIntegrityError(
                    f"{job_name}/{trial_name}: result.json is not a file"
                )
            try:
                result = TrialResult.model_validate_json(result_path.read_text())
            except Exception as error:
                raise LifecycleIntegrityError(
                    f"{job_name}/{trial_name}: invalid result.json: {error}"
                ) from error

        live_path = trial_dir / "media" / "live.json"
        recording: DesktopRecordingHeartbeat | None = None
        if live_path.exists():
            if not live_path.is_file():
                raise LifecycleIntegrityError(
                    f"{job_name}/{trial_name}: media/live.json is not a file"
                )
            try:
                recording = DesktopRecordingHeartbeat.model_validate_json(
                    live_path.read_text()
                )
            except Exception as error:
                raise LifecycleIntegrityError(
                    f"{job_name}/{trial_name}: invalid media/live.json: {error}"
                ) from error

        view = classify_trial_lifecycle(
            lifecycle,
            result=result,
            recording=recording,
            observed_at=observed_at or self._clock(),
        )
        return TrialObservation(
            lifecycle=lifecycle,
            result=result,
            recording=recording,
            view=view,
        )
