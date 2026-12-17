from enum import Enum


class EnvironmentType(str, Enum):
    DOCKER = "docker"
    LIFEWORLD_LOCAL = "lifeworld-local"
