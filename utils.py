from pathlib import Path
from typing import Any
import json


def get_test_config(test_config: str) -> dict[str, Any]:
    """Read the config file and return the content as a dictionary.

    :param test_config: Path to the config file.
    :type test_config: str
    :return: The content of the config file as a dictionary.
    :rtype: dict[str, Any]
    :raises FileNotFoundError: If the config file does not exist.
    """
    config_file = Path(test_config)
    if config_file.exists():
        return json.loads(config_file.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"Config file {test_config} not found")