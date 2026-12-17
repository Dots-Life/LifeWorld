import importlib
import logging
from pathlib import Path

from harbor.environments.base import BaseEnvironment
from harbor.models.environment_type import EnvironmentType
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.config import EnvironmentConfig as TrialEnvironmentConfig
from harbor.models.trial.paths import TrialPaths

_ENVIRONMENT_IMPORTS: dict[EnvironmentType, tuple[str, str]] = {
    EnvironmentType.DOCKER: (
        "harbor.environments.docker.docker",
        "DockerEnvironment",
    ),
    EnvironmentType.LIFEWORLD_LOCAL: (
        "harbor.environments.lifeworld",
        "LifeWorldLocalEnvironment",
    ),
}


class EnvironmentFactory:
    _ENVIRONMENT_CACHE: dict[EnvironmentType, type[BaseEnvironment]] = {}

    @classmethod
    def default_executor_threads(cls, config: TrialEnvironmentConfig) -> int | None:
        """Read a backend's concurrency default without creating an environment."""
        if config.import_path is not None:
            if ":" not in config.import_path:
                raise ValueError(
                    "Import path must be in format 'module.path:ClassName'"
                )
            module_path, class_name = config.import_path.split(":", 1)
            environment_class = getattr(
                importlib.import_module(module_path), class_name
            )
        elif config.type is not None:
            environment_class = cls._get_environment_class(config.type)
        else:
            return None
        return getattr(environment_class, "default_executor_threads", None)

    @classmethod
    def _get_environment_class(
        cls,
        type: EnvironmentType,
    ) -> type[BaseEnvironment]:
        if type in cls._ENVIRONMENT_CACHE:
            return cls._ENVIRONMENT_CACHE[type]

        if type not in _ENVIRONMENT_IMPORTS:
            raise ValueError(
                f"Unsupported environment type: {type}. This could be because the "
                "environment is not registered in the EnvironmentFactory or because "
                "the environment type is invalid."
            )

        module_path, class_name = _ENVIRONMENT_IMPORTS[type]
        try:
            module = importlib.import_module(module_path)
        except ImportError as e:
            raise ImportError(
                f"Failed to import environment backend for {type}: {module_path}. "
                "Install the optional dependencies for this environment type or "
                "choose another environment."
            ) from e

        try:
            environment_class = getattr(module, class_name)
        except AttributeError as e:
            raise ValueError(
                f"Environment backend {module_path} has no class {class_name}"
            ) from e

        cls._ENVIRONMENT_CACHE[type] = environment_class
        return environment_class

    @classmethod
    def create_environment(
        cls,
        type: EnvironmentType,
        environment_dir: Path,
        environment_name: str,
        session_id: str,
        trial_paths: TrialPaths,
        task_env_config: EnvironmentConfig,
        logger: logging.Logger | None = None,
        **kwargs,
    ) -> BaseEnvironment:
        environment_class = cls._get_environment_class(type)

        return environment_class(
            environment_dir=environment_dir,
            environment_name=environment_name,
            session_id=session_id,
            trial_paths=trial_paths,
            task_env_config=task_env_config,
            logger=logger,
            **kwargs,
        )

    @classmethod
    def run_preflight(
        cls,
        type: EnvironmentType | None,
        import_path: str | None = None,
    ) -> None:
        """Run credential preflight checks for the given environment type."""
        if import_path is not None:
            if ":" not in import_path:
                return
            module_path, class_name = import_path.split(":", 1)
            try:
                module = importlib.import_module(module_path)
                env_class = getattr(module, class_name)
                if hasattr(env_class, "preflight"):
                    env_class.preflight()
            except (ImportError, AttributeError):
                pass
            return

        if type is None or type not in _ENVIRONMENT_IMPORTS:
            return

        cls._get_environment_class(type).preflight()

    @classmethod
    def create_environment_from_import_path(
        cls,
        import_path: str,
        environment_dir: Path,
        environment_name: str,
        session_id: str,
        trial_paths: TrialPaths,
        task_env_config: EnvironmentConfig,
        logger: logging.Logger | None = None,
        **kwargs,
    ) -> BaseEnvironment:
        """
        Create an environment from an import path.

        Args:
            import_path (str): The import path of the environment. In the format
                'module.path:ClassName'.

        Returns:
            BaseEnvironment: The created environment.

        Raises:
            ValueError: If the import path is invalid.
        """
        if ":" not in import_path:
            raise ValueError("Import path must be in format 'module.path:ClassName'")

        module_path, class_name = import_path.split(":", 1)

        try:
            module = importlib.import_module(module_path)
        except ImportError as e:
            raise ValueError(f"Failed to import module '{module_path}': {e}") from e

        try:
            Environment = getattr(module, class_name)
        except AttributeError as e:
            raise ValueError(
                f"Module '{module_path}' has no class '{class_name}'"
            ) from e

        return Environment(
            environment_dir=environment_dir,
            environment_name=environment_name,
            session_id=session_id,
            trial_paths=trial_paths,
            task_env_config=task_env_config,
            logger=logger,
            **kwargs,
        )

    @classmethod
    def create_environment_from_config(
        cls,
        config: TrialEnvironmentConfig,
        environment_dir: Path,
        environment_name: str,
        session_id: str,
        trial_paths: TrialPaths,
        task_env_config: EnvironmentConfig,
        logger: logging.Logger | None = None,
        **kwargs,
    ) -> BaseEnvironment:
        """
        Create an environment from an environment configuration.

        Args:
            config (TrialEnvironmentConfig): The configuration of the environment.

        Returns:
            BaseEnvironment: The created environment.

        Raises:
            ValueError: If the configuration is invalid.
        """
        env_constructor_kwargs = {
            "override_cpus": config.override_cpus,
            "override_memory_mb": config.override_memory_mb,
            "override_storage_mb": config.override_storage_mb,
            "override_gpus": config.override_gpus,
            "suppress_override_warnings": config.suppress_override_warnings,
            "mounts_json": config.mounts_json,
            "persistent_env": config.env,
            **config.kwargs,
            **kwargs,
        }

        if config.import_path is not None:
            return cls.create_environment_from_import_path(
                config.import_path,
                environment_dir=environment_dir,
                environment_name=environment_name,
                session_id=session_id,
                trial_paths=trial_paths,
                task_env_config=task_env_config,
                logger=logger,
                **env_constructor_kwargs,
            )
        elif config.type is not None:
            return cls.create_environment(
                type=config.type,
                environment_dir=environment_dir,
                environment_name=environment_name,
                session_id=session_id,
                trial_paths=trial_paths,
                task_env_config=task_env_config,
                logger=logger,
                **env_constructor_kwargs,
            )
        else:
            raise ValueError(
                "At least one of environment type or import_path must be set."
            )
