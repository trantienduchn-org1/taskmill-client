from importlib.metadata import version

DISTRIBUTION_NAME = "taskmill-client"


def client_version() -> str:
    return version(DISTRIBUTION_NAME)


def user_agent() -> str:
    return f"{DISTRIBUTION_NAME}/{client_version()}"
