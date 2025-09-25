"""Plugin to capture browser/app details, screenshots, and custom errors."""

import base64
import datetime
import json
import os
import traceback
from collections.abc import Generator
from typing import Any

import pytest
from playwright.sync_api import Browser
from pytest_elk_reporter import ElkReporter
from pytest_html import extras

from utils import get_test_config


class CustomElkHtmlReport:
    """Capture browser and application details and step-level errors."""

    _env_details: dict[str, str] = {}
    _error_summaries: dict[str, Any] = {}
    _feature_scenario_map: dict[str, dict[str, str]] = {}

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
        """Classify the root cause based on the error message.

        :param msg: The error message to classify.
        :type msg: str
        :return: A string describing the root cause of the error.
        :rtype: str
        """
        msg = msg.lower()

        cause = "Generic error: check traceback"
        if "page.goto: net::err_connection_timed_out" in msg:
            cause = "VPN issue"
        elif "page.goto: net::err_network_changed" in msg:
            cause = "Network changed: Possible VPN reconnect or network switch"
        elif "page.goto: net::err_name_not_resolved" in msg:
            cause = "Internet or DNS issue"
        elif "assert" in msg:
            cause = "Assertion error: Expected Text/Value not found"
        elif "timeout" in msg and "waiting for locator" in msg:
            cause = "Specific Locator/Element is not found in the page"
        elif "valueerror" in msg and "not available" in msg:
            cause = "Specific option/value is not available"
        elif "indexerror" in msg:
            cause = "Dropdown is not loaded fully (Index error)"
        elif "timeouterror" in msg:
            cause = "Timeout issue"
        elif 'timeout' in msg and 'waiting for event "download"' in msg:
            cause = 'Download event timeout: File download did not start as expected'

        return cause

    def extract_fail_line_from_traceback(self, exc: BaseException) -> str:
        """Extract the most relevant line from the traceback.

        :param exc: The exception object from which to extract the traceback.
        :type exc: BaseException
        :return: The most relevant line from the traceback.
        :rtype: str
        """
        if hasattr(exc, "type") and hasattr(exc, "value") and hasattr(exc, "tb"):
            tb_lines = traceback.format_exception(exc.type, exc.value, exc.tb)
        else:
            tb_lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        preferred_paths = ["steps/", "lib/"]
        app_level_lines = [
            line.strip()
            for line in tb_lines
            if any(line.strip().startswith(path) for path in preferred_paths)
        ]
        # Fallback: Find "File" lines not from .venv or site-packages
        fallback_lines = [
            line.strip()
            for line in tb_lines
            if "File" in line
            and not any(folder in line for folder in [".venv", "site-packages"])
        ]
        if app_level_lines:
            return app_level_lines[0]
        if fallback_lines:
            return fallback_lines[0]
        return "Unknown failure location"

    def _attach_screenshot_to_report(self, report: Any) -> None:
        """Attach an HTML screenshot to the report if it exists.

        :param report: The pytest report object.
        :type report: Any
        """
        if hasattr(report, "screenshot_path") and os.path.exists(
            report.screenshot_path
        ):
            with open(report.screenshot_path, "rb") as image:
                encoded = base64.b64encode(image.read()).decode("utf-8")
            html_img = (
                f'<img src="data:image/png;base64,{encoded}" '
                f'style="max-width:600px; max-height:400px;" '
                f'onclick="window.open(this.src)" />'
            )
            extra = getattr(report, "extra", [])
            extra.append(extras.html(html_img))
            report.extra = extra

    def _attach_error_summary_to_report(
        self, report: Any, item: Any, call: Any
    ) -> None:
        """Attach a structured error summary to the report.

        :param report: The pytest report object.
        :type report: Any
        :param item: The pytest item being reported.
        :type item: Any
        :param call: The pytest call info object.
        :type call: Any
        """
        if report.failed:
            error_summary = self._error_summaries.get(item.nodeid)
            if not error_summary and call.excinfo:
                exc = call.excinfo
                error_msg = str(exc.value)
                fail_line = self.extract_fail_line_from_traceback(exc)
                cause = self._classify_error_cause(error_msg)
                call_log = getattr(exc.value, "args", [""])[0]
                error_summary = (
                    f"Test Failed:\n"
                    f"{fail_line.strip()}\n"
                    f"Root Cause: {cause}\n"
                    f"Error: {error_msg}\n"
                    f"Call log:\n  {call_log}"
                )
            report.error_summary = error_summary
            report.longrepr = None
            report.longrepr = error_summary

    def _get_start_and_end_time(self, report: Any) -> tuple[str | None, str | None]:
        """Calculate start and end time for the test report.

        :param report: The pytest report object.
        :type report: Any
        :return: A tuple containing the start time and end time in ISO format.
        :rtype: tuple[str | None, str | None]
        """
        end_time = datetime.datetime.now(datetime.timezone.utc).isoformat()
        duration = getattr(report, "duration", None)
        start_time = None
        if duration is not None:
            try:
                start_time = (
                    datetime.datetime.fromisoformat(end_time)
                    - datetime.timedelta(seconds=duration)
                ).isoformat()
            except ValueError:
                start_time = None
        return start_time, end_time

    @pytest.fixture(scope="session", autouse=True)
    def report_formal_version_to_elk(
        self, pytestconfig: pytest.Config, browser: Browser
    ) -> None:
        """Report environment details to elk.

        :param pytestconfig: pytest config
        :type pytestconfig: pytest.Config
        :param browser: browser instance
        :type browser: Browser
        """
        config_path = pytestconfig.getoption("test_config")
        test_config = get_test_config(config_path) if config_path else {}
        browser_name = (
            pytestconfig.getoption("browser_channel") or browser.browser_type.name
        )
        self._env_details = {
            "browser_type": browser_name,
            "browser_version": browser.version,
            "application_url": test_config.get("Base-URL", "Not Found"),
            "application_name": "Portal",
        }

        elk: ElkReporter = pytestconfig.pluginmanager.get_plugin(
            "elk-reporter-runtime",
        )
        elk.session_data.update(**self._env_details)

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

    @pytest.fixture(scope="session", autouse=True)
    def create_screenshots_dir(self) -> None:
        """Create a directory for screenshots if it doesn't exist."""
        os.makedirs("results/screenshots", exist_ok=True)

    @pytest.fixture(autouse=True)
    def capture_screenshot_on_finish(
        self, request: pytest.FixtureRequest
    ) -> Generator[None, None, None]:
        """Capture a screenshot after each test.

        :param request: The pytest fixture request object.
        :type request: pytest.FixtureRequest
        :yield: None
        :rtype: Generator[None, None, None]
        """
        page = request.getfixturevalue("page")
        yield
        screenshot_path = f"results/screenshots/{request.node.name}.png"
        page.screenshot(path=screenshot_path, full_page=True)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(
        self, item: pytest.Item, call: pytest.CallInfo
    ) -> Any:
        """Capture test results and attach screenshots and error summaries.

        :param item: The pytest item being reported.
        :type item: pytest.Item
        :param call: The pytest call info object.
        :type call: pytest.CallInfo
        :yield: The outcome of the test.
        :rtype: Any
        """
        outcome = yield
        report = outcome.get_result()
        report.screenshot_path = f"results/screenshots/{item.name}.png"

        if report.when != "call":
            return

        self._attach_screenshot_to_report(report)
        self._attach_error_summary_to_report(report, item, call)
        # Calculate start and end time
        start_time, end_time = self._get_start_and_end_time(report)

        elk: ElkReporter = item.config.pluginmanager.get_plugin("elk-reporter-runtime")
        feature_info = self._feature_scenario_map.get(item.nodeid, {})
        error_info = self._error_summaries.get(item.nodeid, {})

        test_data = {
            "nodeid": item.nodeid,
            "outcome": report.outcome,
            "browser_type": self._env_details.get("browser_type"),
            "browser_version": self._env_details.get("browser_version"),
            "application_url": self._env_details.get("application_url"),
            "application_name": self._env_details.get("application_name"),
            "duration": getattr(report, "duration", None),
            "start_time": start_time,
            "end_time": end_time,
            "feature": feature_info.get("feature"),
            "scenario": feature_info.get("scenario"),
            "steps": feature_info.get("steps", []),
        }

        if report.failed:
            test_data.update(error_info)

        print("\n[PUSHING TO ELK PAYLOAD]")
        print(json.dumps(test_data, indent=2, ensure_ascii=False)[:4000])

        try:
            elk.post_to_elasticsearch(test_data)
        except Exception:  # pylint: disable=broad-except
            print("[DEBUG] ELK POST failed (expected in local)")

        # Add scenario steps and error summary to the log/trace area
        if hasattr(report, "sections"):
            steps_raw: str | list[str] = feature_info.get("steps", [])
            if isinstance(steps_raw, str):
                steps: list[str] = steps_raw.split("\n")
            else:
                steps = steps_raw
            if steps:
                report.sections.append(("Scenario Steps", "\n".join(steps)))
            if report.failed:
                # Add the human-readable error summary
                # pylint: disable=protected-access
                error_summary = getattr(item, "_error_summary", None)
                if error_summary:
                    report.sections.append(("Error Summary", str(error_summary)))

    @pytest.hookimpl(optionalhook=True)
    def pytest_html_results_table_header(self, cells: list[str]) -> None:
        """Add screenshot column to the HTML report table header.

        :param cells: The list of cells in the HTML report table header.
        :type cells: list[str]
        """
        cells.insert(2, "<th>Screenshot</th>")

    @pytest.hookimpl(optionalhook=True)
    def pytest_html_results_table_row(self, report: Any, cells: list[str]) -> None:
        """Add screenshot and failed reason summary cells to the HTML report table.

        :param report: The pytest report object.
        :type report: Any
        :param cells: The list of cells in the HTML report table row.
        :type cells: list[str]
        """
        img_cell = ""
        if hasattr(report, "screenshot_path") and os.path.exists(
            report.screenshot_path
        ):
            with open(report.screenshot_path, "rb") as image:
                encoded = base64.b64encode(image.read()).decode("utf-8")
            img_cell = (
                f'<img src="data:image/png;base64,{encoded}" '
                f'style="max-width:200px; max-height:100px;" '
                f'onclick="window.open(this.src)" />'
            )
        cells.insert(2, f"<td>{img_cell}</td>")

        # Add failed reason summary column
        reason_cell = ""
        if hasattr(report, "error_summary") and report.failed:
            reason_cell = f"<pre style='max-width:300px; white-space:pre-wrap;'>{report.error_summary}</pre>"
        cells.insert(3, f"<td>{reason_cell}</td>")

    # pylint: disable=too-many-arguments
    def pytest_bdd_step_error(
        self,
        request: pytest.FixtureRequest,
        feature: Any,
        scenario: Any,
        step: Any,
        exception: Exception,
    ) -> None:
        """Capture step-level errors and save structured error data.

        :param request: The pytest fixture request object.
        :type request: pytest.FixtureRequest
        :param feature: The feature object from pytest-bdd.
        :type feature: Any
        :param scenario: The scenario object from pytest-bdd.
        :type scenario: Any
        :param step: The step object from pytest-bdd.
        :type step: Any
        :param exception: The exception raised during the step.
        :type exception: Exception
        """
        error_type = type(exception).__name__
        error_msg = str(exception)
        fail_line = self.extract_fail_line_from_traceback(exception)
        trimmed_msg = "\n".join(error_msg.strip().splitlines()[:3])
        cause = self._classify_error_cause(error_msg)

        # Only update feature/scenario, never touch steps
        if request.node.nodeid not in self._feature_scenario_map:
            self._feature_scenario_map[request.node.nodeid] = {}
        self._feature_scenario_map[request.node.nodeid]["feature"] = getattr(
            feature, "name", None
        )
        self._feature_scenario_map[request.node.nodeid]["scenario"] = getattr(
            scenario, "name", None
        )

        # Remove all_steps usage, as steps are now only set in before_scenario
        self._error_summaries[request.node.nodeid] = {
            "Error Type": f"{error_type}",
            "Error_Cause": f"{cause}",
            "Failed-Step": (
                f"{getattr(step, 'keyword', '')} {getattr(step, 'name', '')}"
            ),
            "Error-Message": f"{trimmed_msg}",
            "Failed-Line": f"{fail_line}",
        }

        # Set error_summary string for HTML reporting (now as a public attribute)
        summary = (
            f"Test Failed:\n"
            f"Feature: {getattr(feature, 'name', '')}\n"
            f"Scenario: {getattr(scenario, 'name', '')}\n"
            f"Step: {getattr(step, 'keyword', '')} {getattr(step, 'name', '')}\n"
            f"Error Type: {error_type}\n"
            f"Cause: {cause}\n"
            f"Fail line: {fail_line}\n"
            f"Message: {trimmed_msg}\n"
        )
        # Assign as a public attribute instead of _error_summary
        request.node.error_summary = summary  # type: ignore[attr-defined]

    def pytest_bdd_before_scenario(
        self,
        request: pytest.FixtureRequest,
        feature: Any,
        scenario: Any,
    ) -> None:
        """Capture feature, scenario, and all steps before scenario runs.

        :param request: The pytest fixture request object.
        :type request: pytest.FixtureRequest
        :param feature: The feature object from pytest-bdd.
        :type feature: Any
        :param scenario: The scenario object from pytest-bdd.
        :type scenario: Any
        """
        all_steps = [f"{s.keyword} {s.name}" for s in getattr(scenario, "steps", [])]
        self._feature_scenario_map[request.node.nodeid] = {
            "feature": getattr(feature, "name", ""),
            "scenario": getattr(scenario, "name", ""),
            "steps": "\n".join(
                all_steps
            ),  # Store as a single string for mypy compatibility
        }
