import datetime
import json
import logging
import traceback
import pytest
import requests
import pytz

from typing import Any
from playwright.sync_api import Browser
from datetime import datetime, timedelta, timezone
from playwright.sync_api import sync_playwright
from utils import get_test_config


class CustomElkPlugin:
    def __init__(self):
        self.env_details = {}
        self.test_results = []
        self.error_summaries = {}
        self.feature_map = {}
        self.logger = logging.getLogger(__name__)
        self.logger.setLevel(logging.DEBUG)

        self.es_address = None
        self.es_index = None
        self.auth = None

    def _convert_to_title_case(self, input_string: str) -> str:
        # Split the string by underscores
        words = input_string.split("_")
        # Capitalize the first letter of each word and join them with spaces
        title_case_string = " ".join(word.capitalize() for word in words)
        return title_case_string

    def _get_boardfarm_html_table_report(
        self,
        table_data: dict[str, str],
    ) -> str:
        td_style = "border: 1px solid #E6E6E6; padding: 3px; color: #555;"
        table_contents = [
            "<tr>"
            f'<td style="{td_style}">'
            f"<strong>{self._convert_to_title_case(title)}</strong>"
            "</td>"
            f'<td style="{td_style} min-width: 360px;">{content}</td>'
            "</tr>"
            for title, content in table_data.items()
        ]
        return f'<table><tbody>{"".join(table_contents)}</tbody></table>'
    

    def _classify_error_cause(self, msg: str) -> str:
        msg = msg.lower()
        if "assert" in msg:
            return "Assertion error: Expected Text/Value not found"
        elif "timeout" in msg:
            return "Timeout: Element or page not responding"
        elif "indexerror" in msg:
            return "IndexError – list access before full load"
        elif "valueerror" in msg:
            return "ValueError – Unknown Option or Type"
        return "Generic error: Check traceback"

    def extract_fail_line_from_traceback(self, exc: BaseException) -> str:
        tb_lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        for line in tb_lines:
            if "File" in line and not any(folder in line for folder in [".venv", "site-packages"]):
                return line.strip()
        return tb_lines[-1] if tb_lines else "Unknown failure line"

    def _get_start_and_end_time(self, report: Any) -> tuple[str | None, str | None]:
        """Calculate start and end time for the test report.

        :param report: The pytest report object.
        :type report: Any
        :return: A tuple containing the start time and end time in ISO format.
        :rtype: tuple[str | None, str | None]
        """
        end_time = datetime.now(timezone.utc).isoformat()
        duration = getattr(report, "duration", None)
        start_time = None
        if duration is not None:
            try:
                start_time = (
                    datetime.fromisoformat(end_time)
                    - timedelta(seconds=duration)
                ).isoformat()
            except ValueError:
                pass
        return start_time, end_time

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: Any) -> Any:
        outcome = yield
        report = outcome.get_result()

        if report.when != "call":
            return
        start_time, end_time = self._get_start_and_end_time(report)
        feature_info = self.feature_map.get(item.nodeid, {})
        error_info = self.error_summaries.get(item.nodeid, {})
        session_start_time = datetime.now(pytz.utc)
        test_data = {
            "nodeid": item.nodeid,
            "outcome": report.outcome,
            "duration": getattr(report, "duration", None),
            "start_time": start_time,
            "end_time": end_time,
            "feature": feature_info.get("feature"),
            "scenario": feature_info.get("scenario"),
            "steps": feature_info.get("steps", []),
            "session_start_time": session_start_time.isoformat(),
        }

        test_data.update(self.env_details)

        if report.failed:
            test_data.update(error_info)
        print("[ELK TEST DATA]:", json.dumps(test_data, indent=2, ensure_ascii=False))

        self.test_results.append(test_data)

    def pytest_bdd_before_scenario(self, request, feature, scenario):
        all_steps = [f"{step.keyword} {step.name}" for step in scenario.steps]
        self.feature_map[request.node.nodeid] = {
            "feature": feature.name,
            "scenario": scenario.name,
            "steps": all_steps,
        }

    def pytest_configure(self, config: pytest.Config):
        config_path = config.getoption("test_config")
        test_config = get_test_config(config_path) if config_path else {}
        self._env_details = {
            "application_url": test_config.get("Base-URL", "Not Found"),
            "application_name": "Portal_testing",
            "browsers": []  # Will populate in next step
        }
        self.es_address = config.getini("es_address")
        self.es_index = config.getini("es_index_name")
        username = config.getoption("es_username")
        password = config.getoption("es_password")
        if username and password:
            self.auth = (username, password)

    def pytest_bdd_step_error(self, request, feature, scenario, step, exception):
        error_type = type(exception).__name__
        error_msg = str(exception)
        fail_line = self.extract_fail_line_from_traceback(exception)
        trimmed_msg = "\n".join(error_msg.strip().splitlines()[:3])
        cause = self._classify_error_cause(error_msg)

        if request.node.nodeid not in self.feature_map:
            self.feature_map[request.node.nodeid] = {}

        self.feature_map[request.node.nodeid]["feature"] = getattr(feature, "name", "")
        self.feature_map[request.node.nodeid]["scenario"] = getattr(scenario, "name", "")

        self.error_summaries[request.node.nodeid] = {
            "error_type": error_type,
            "error_cause": cause,
            "failed_step": f"{step.keyword} {step.name}",
            "error_message": trimmed_msg,
            "failed_line": fail_line,
        }

    def pytest_sessionfinish(self, session, exitstatus):
        for test_data in self.test_results:
            try:
                url = f"{self.es_address}/{self.es_index}/_doc"
                print("[ELK REQUEST BODY]:", json.dumps(test_data, indent=2, ensure_ascii=False))
                response = requests.post(url, json=test_data, auth=self.auth)
                print("[ELK RESPONSE STATUS]:", response.status_code)
                print("[ELK RESPONSE BODY]:", response.text)
                response.raise_for_status()
                self.logger.info(f"✅ Report pushed for: {test_data['nodeid']}")
            except Exception as e:
                self.logger.error(f"❌ Failed to push for {test_data['nodeid']}: {e}")

    def pytest_configure(self, config: pytest.Config):
        config_path = config.getoption("test_config")
        test_config = get_test_config(config_path) if config_path else {}

        self._env_details = {
            "application_url": test_config.get("Oasis-Base-URL", "Not Found"),
            "application_name": "Oasis-Portal_testing",
            "browsers": []  # Will populate in next step
        }

        self.es_address = config.getini("es_address")
        self.es_index = config.getini("es_index_name")
        username = config.getoption("es_username")
        password = config.getoption("es_password")
        if username and password:
            self.auth = (username, password)


    def pytest_sessionstart(self, session):
        try:
            with sync_playwright() as p:
                browsers_info = []
                for browser_type in [p.chromium, p.firefox, p.webkit]:
                    browser_name = browser_type.name
                    browser = browser_type.launch(headless=True)
                    version = browser.version
                    browser.close()
                    browsers_info.append({
                        "browser_type": browser_name,
                        "browser_version": version
                    })

                self._env_details["browsers"] = browsers_info

        except Exception as e:
            self._env_details["browsers"] = [{
                "browser_type": "unknown",
                "browser_version": f"Error: {e}"
            }]

    
    @pytest.hookimpl(optionalhook=True)
    def pytest_html_results_summary(self, prefix: list[str]) -> None:
        """Update the html report with boardfarm deployment and environment details.

        :param prefix: html report postfix content list
        :type prefix: list[str]
        """
        prefix.extend(
            [
                self._get_boardfarm_html_table_report(self._env_details),
            ],
        )

