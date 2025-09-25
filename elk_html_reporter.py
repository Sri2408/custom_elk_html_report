"""Plugin to capture browser/app details, screenshots, and custom errors."""

import base64
import html
import json
import logging
import os
import re
import traceback
from collections.abc import Generator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import pytest_html
from playwright.sync_api import Browser
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from pytest_elk_reporter import ElkReporter

from utils import get_test_config


class CustomElkHtmlReport:
    """Capture browser and application details and step-level errors."""

    _env_details: dict[str, str] = {}
    _error_summaries: dict[str, Any] = {}
    _feature_scenario_map: dict[str, dict[str, str | list[str]]] = {}
    _gherkin_keywords = ("Given", "When", "Then", "And")
    logger = logging.getLogger(__name__)

    def _convert_to_title_case(self, input_string: str) -> str:
        """Convert a string to title case by capitalizing the first letter of each word.

        :param input_string: The string to convert to title case.
        :type input_string: str
        :return: The input string converted to title case.
        """
        # Split the string by underscores
        words = input_string.split("_")
        # Capitalize the first letter of each word and join them with spaces
        title_case_string = " ".join(word.capitalize() for word in words)
        return title_case_string

    def _get_boardfarm_html_table_report(
        self,
        table_data: dict[str, str],
    ) -> str:
        """Generate an HTML table report for boardfarm deployment & environment details.

        :param table_data: A dictionary containing the data to be displayed in table.
        :type table_data: dict[str, str]
        :return: An HTML string representing the table.
        :rtype: str
        """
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
        if (
            "page.goto: net::err_connection_timed_out" in msg
            or "page.goto: net::err_network_changed" in msg
        ):
            cause = "Connection Timeout"
        elif "page.goto: net::err_name_not_resolved" in msg:
            cause = "Internet or DNS issue"
        elif "assert" in msg:
            cause = "Assertion error: Expected Text/Value not found"
            # 🔎 Locator issue rule (all 3 must exist)
        elif all(
            keyword in msg
            for keyword in ["timeout", "locator.click", "waiting for locator"]
        ):
            cause = "TimeoutError: Missing locator  or Locator not found"
        elif "valueerror" in msg and "not available" in msg:
            cause = "ValueError: Unknown Option/Value"
        elif "timeout" in msg and 'waiting for event "download"' in msg:
            cause = "TimeoutError: File download did not start as expected"
        elif "timeouterror" in msg:
            cause = "TimeoutError: Others, check stacktrace"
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
        return "Unknown cause of failure, check traceback"

    def _get_start_and_end_time(self, report: Any) -> tuple[str | None, str | None]:
        """Return ISO 8601 UTC start and end time strings for ELK logging.

        :param report: The pytest report object.
        :type report: Any
        :return: A tuple containing start time and end time in ISO format.
        :rtype: tuple[str | None, str | None]
        """
        end_time_dt = datetime.now(timezone.utc)
        end_time = end_time_dt.isoformat()
        duration = getattr(report, "duration", None)
        start_time = None
        if duration is not None:
            try:
                start_time_dt = end_time_dt - timedelta(seconds=duration)
                start_time = start_time_dt.isoformat()
            except ValueError:
                pass
        return start_time, end_time

    @staticmethod
    def format_time_if_needed(val: str) -> str:
        """Convert ISO time for HTML report.

        :param val: The value to format, expected to be a string.
        :type val: str
        :return: The formatted datetime string or the original value if not applicable.
        :rtype: str
        """
        if isinstance(val, str) and "T" in val:
            try:
                dt = datetime.fromisoformat(val)
                return dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]  # Trim to milliseconds
            except ValueError:
                return val
        return val

    def _attach_screenshot_to_report(self, report: Any) -> str:
        """Attach an HTML screenshot to the report if it exists and return img HTML.

        :param report: The pytest report object to which the screenshot will be
            attached.
        :type report: Any
        :return: HTML string containing the embedded screenshot or an empty string
            if no screenshot.
        :rtype: str
        """
        screenshot_path = getattr(report, "screenshot_path", None)
        self.logger.info("Attempting to attach screenshot: %s", screenshot_path)
        exists = os.path.exists(screenshot_path) if screenshot_path else False
        self.logger.info("Checking if file exists: %s", exists)

        if screenshot_path and os.path.exists(screenshot_path):
            try:
                with open(screenshot_path, "rb") as image:
                    encoded = base64.b64encode(image.read()).decode("utf-8")
                html_img = (
                    f'<img src="data:image/png;base64,{encoded}" '
                    f'style="max-width:300px; max-height:200px; cursor:pointer;" '
                    f'onclick="(function(){{var w=window.open();'
                    f"w.document.write('<img src=\\'data:image/png;base64,{encoded}\\' "
                    f"style=\\'max-width:100%;max-height:100%;\\'/>');"
                    f'}})()" />'
                )
                extra = getattr(report, "extra", [])
                extra.append(pytest_html.extras.html(html_img))
                report.extra = extra
                self.logger.info(
                    "Screenshot attached successfully: %s", screenshot_path
                )
                return html_img
            except OSError as e:
                self.logger.error("Failed to read screenshot: %s", e)
        else:
            self.logger.warning("Screenshot not found: %s", screenshot_path)

        return ""

    def _format_error_information(self, nodeid: str) -> str:
        """Format error details into a clean multi-line block.

        :param nodeid: The unique identifier for the test node.
        :type nodeid: str
        :return: A formatted string containing error details.
        :rtype: str
        """
        error_summaries = self._error_summaries.get(nodeid, {})
        details = [
            ("Error Type", "error_type"),
            ("Error Cause", "error_cause"),
            ("Error Message", "error_message"),
            ("Failed Line", "failed_line"),
        ]
        lines = []
        for label, key in details:
            value = error_summaries.get(key, "-")
            # Handle multi-line values with proper indentation
            if isinstance(value, str) and "\n" in value:
                formatted_value = f"{label} : {value.splitlines()[0]}"
                continuation = "\n".join(
                    f"{' ' * (len(label) + 3)}{line}" for line in value.splitlines()[1:]
                )
                lines.append(f"{formatted_value}\n{continuation}")
            else:
                lines.append(f"{label} : {value}")
        return "\n".join(lines)

    def _get_traceback(self, call: pytest.CallInfo, report: Any) -> str:
        """Extract and return traceback logs.

        :param call: The pytest call info object, if available.
        :type call: pytest.CallInfo | None
        :param report: The pytest report object.
        :type report: Any
        :return: A string containing the traceback logs.
        :rtype: str
        """
        if call and getattr(call, "excinfo", None) and call.excinfo is not None:
            # Use public attributes instead of _excinfo
            return "".join(traceback.format_tb(call.excinfo.tb))
        if hasattr(report, "longreprtext"):
            return str(report.longreprtext)
        return ""

    def _update_report_sections(
        self,
        report: Any,
        test_data: dict[str, Any],
        item: pytest.Item,
        call: pytest.CallInfo = None,
    ) -> None:
        """Update the report.sections with test data, error summary, and traceback logs.

        :param report: The pytest report object.
        :type report: Any
        :param test_data: The test data dictionary containing feature, scenario, steps.
        :type test_data: dict[str, Any]
        :param item: The pytest item being reported.
        :type item: pytest.Item
        :param call: The pytest call info object, if available.
        :type call: pytest.CallInfo | None
        """
        gherkin_txt = self._format_gherkin_block(
            feature=test_data.get("feature"),
            scenario=test_data.get("scenario"),
            steps=test_data.get("steps"),
        )
        report.sections.append(("Test case", gherkin_txt))
        if report.failed:
            nodeid = item.nodeid
            if nodeid in self._error_summaries:
                error_info = self._format_error_information(nodeid)
                report.sections.append(
                    ("Testcase Failed - Error Information", error_info)
                )
                failed_step = self._error_summaries[nodeid].get("failed_step")
                if failed_step:
                    report.sections.append(("Failed Step", failed_step))
            tb_str = self._get_traceback(call, report)
            if tb_str:
                report.sections.append(("Traceback Logs", tb_str))
            report.longrepr = None

    # pylint: disable-next=too-many-arguments
    def pytest_bdd_step_error(
        self,
        request: pytest.FixtureRequest,
        step: Any,
        exception: Exception,
    ) -> None:
        """Capture step-level errors and save structured error data.

        :param request: The pytest fixture request object.
        :type request: pytest.FixtureRequest
        :param step: The step object from pytest-bdd.
        :type step: Any
        :param exception: The exception raised during the step.
        :type exception: Exception
        """
        error_type = type(exception).__name__
        error_msg = str(exception)
        fail_line = self.extract_fail_line_from_traceback(exception)
        tb_msg = "".join(
            traceback.format_exception(
                type(exception), exception, exception.__traceback__
            )
        )
        trimmed_msg = "\n".join(error_msg.strip().splitlines()[:3])
        cause = self._classify_error_cause(tb_msg)
        self._error_summaries[request.node.nodeid] = {
            "error_type": f"{error_type}",
            "error_cause": f"{cause}",
            "failed_step": f"{getattr(step, 'keyword', '')}"
            f"{getattr(step, 'name', '')}",
            "error_message": f"{trimmed_msg}",
            "failed_line": f"{fail_line}",
        }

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
            "steps": all_steps,
        }

    # pylint: disable-next=too-many-locals
    def _format_gherkin_block(
        self,
        feature: str | None,
        scenario: str | None,
        steps: list[str] | tuple[str, ...] | None,
    ) -> str:
        """Format a Gherkin block with feature, scenario, and steps.

        :param feature: The feature name.
        :type feature: str | None
        :param scenario: The scenario name.
        :type scenario: str | None
        :param steps: A list or tuple of step strings.
        :type steps: list[str] | tuple[str, ...] | None
        :return: A formatted Gherkin block as a string.
        :rtype: str
        """
        feature = feature or "<no feature>"
        scenario = scenario or "<no scenario>"
        raw_steps = list(steps) if steps else []

        step_header_indent = "    "
        doc_indent = "      "
        pattern = rf'^({"|".join(self._gherkin_keywords)})\b'
        kw_pattern = re.compile(pattern, re.IGNORECASE)

        lines_out: list[str] = [f"Feature: {feature}", "", f"  Scenario: {scenario}"]
        current_doc: list[str] = []

        def flush_doc() -> None:
            if current_doc:
                lines_out.append(f'{doc_indent}"""')
                for dl in current_doc:
                    safe_dl = dl.replace('"""', '\\"""')
                    lines_out.append(f"{doc_indent}{safe_dl}")
                lines_out.append(f'{doc_indent}"""')
                current_doc.clear()

        for raw in raw_steps:
            if raw is None:
                continue
            text = str(raw).rstrip("\n")
            sub_lines = text.splitlines()
            if not sub_lines:
                continue

            first_line = sub_lines[0].strip()
            remaining_lines = sub_lines[1:]

            if kw_pattern.match(first_line):
                flush_doc()
                lines_out.append(f"{step_header_indent}{first_line}")
                current_doc.extend(remaining_lines)
            else:
                pass

        flush_doc()
        return "\n".join(lines_out)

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
            "application_name": "Portal_Testing",
        }

        elk: ElkReporter = pytestconfig.pluginmanager.get_plugin(
            "elk-reporter-runtime",
        )
        elk.session_data.update(**self._env_details)

    @pytest.fixture(scope="session", autouse=True)
    def create_screenshots_dir(self) -> None:
        """Create a directory for screenshots if it doesn't exist."""
        os.makedirs("results/screenshots", exist_ok=True)

    def sanitize_screenshot_filename(self, name: str) -> str:
        """Sanitize the screenshot filename by removing or replacing invalid characters.

        :param name: The original filename.
        :type name: str
        :return: The sanitized filename.
        :rtype: str
        """
        name = re.sub(r"[<>:\"/\\|?*\[\]]", "_", name)
        return name

    @pytest.fixture(autouse=True)
    def capture_screenshot_on_finish(
        self, request: pytest.FixtureRequest
    ) -> Generator[None, None, None]:
        """Capture a screenshot at the end of each test execution.

        :param request: The pytest fixture request object.
        :type request: pytest.FixtureRequest
        :yields: None
        :rtype: Generator[None, None, None]
        """
        page = request.getfixturevalue("page")
        yield

        # Use consistent naming
        sanitized_name = self.sanitize_screenshot_filename(request.node.name)
        screenshot_path = f"results/screenshots/{sanitized_name}.png"

        # Store on the node for later use
        request.node.screenshot_path = screenshot_path

        try:
            page.screenshot(path=screenshot_path, full_page=True)
            self.logger.info("Screenshot captured: %s", screenshot_path)
        except PlaywrightTimeoutError as e:
            self.logger.error("Screenshot capture failed: %s", e)
            request.node.screenshot_path = None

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

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item: pytest.Item) -> Any:
        """Capture test results and attach screenshots and error summaries.

        :param item: The pytest item being reported.
        :type item: pytest.Item
        :yield: The outcome of the test.
        :rtype: Any
        """
        outcome = yield
        report = outcome.get_result()
        # Get screenshot path from the item if set during capture
        if hasattr(item, "screenshot_path"):
            report.screenshot_path = item.screenshot_path
        else:
            # Fallback using consistent naming
            sanitized_name = self.sanitize_screenshot_filename(item.name)
            report.screenshot_path = f"results/screenshots/{sanitized_name}.png"
        if report.when != "call":
            return
        self._attach_screenshot_to_report(report)
        elk: ElkReporter = item.config.pluginmanager.get_plugin("elk-reporter-runtime")
        start_time, end_time = self._get_start_and_end_time(report)
        report.start_time = start_time
        feature_info = self._feature_scenario_map.get(item.nodeid, {})
        error_info = self._error_summaries.get(item.nodeid, {})
        test_data = {
            "start_time": start_time,
            "end_time": end_time,
            "feature": feature_info.get("feature"),
            "scenario": feature_info.get("scenario"),
            "steps": feature_info.get("steps", []),
        }
        if report.failed:
            test_data.update(error_info)
        if item.nodeid in elk.test_data:
            elk.test_data[item.nodeid].update(**test_data)
            self.logger.info("[PUSHING TO ELK PAYLOAD]")
            self.logger.info(json.dumps(test_data, indent=2, ensure_ascii=False))
        else:
            elk.test_data[item.nodeid] = test_data
            self.logger.debug("[customized data to ELK]")
            self.logger.debug(json.dumps(test_data, indent=2, ensure_ascii=False))
        if hasattr(report, "sections"):
            self._update_report_sections(report, test_data, item)

    @pytest.hookimpl(optionalhook=True)
    def pytest_html_results_table_header(self, cells: list[str]) -> None:
        """Add custom column to HTML report table header suppress link header.

        :param cells: The list of cells in the HTML report table header.
        :type cells: list[str]
        """
        if cells:
            cells.pop()
        if len(cells) > 1:
            cells[1] = (
                '<th style="width: 15%; max-width: 200px; '
                'word-wrap: break-word; overflow-wrap: break-word;">'
                'Test</th>')
        cells.insert(2, "<th>Screenshot</th>")
        cells.insert(3, "<th>Failure Cause</th>")
        cells.insert(4, "<th>Failure Summary Report</th>")
        cells.insert(5, "<th>Test Start Time (UTC)</th>")

    @pytest.hookimpl(optionalhook=True)
    def pytest_html_results_table_row(self, report: Any, cells: list[str]) -> None:
        """Customize the HTML report table row and suppress the link column.

        :param report: The pytest report object.
        :type report: Any
        :param cells: The list of cells in the HTML report table row.
        :type cells: list[str]
        """

        def get_error_details(report: Any) -> tuple[str, str, str]:
            """Extract error cause, tooltip, and summary message for failed tests.

            :param report: The pytest report object.
            :type report: Any
            :return: A tuple containing failure cause, tooltip message,
                    failed summary report.
            :rtype: tuple[str, str, str]
            """
            failure_cause, tooltip_msg, failed_summary_report = "-", "", "-"
            if getattr(report, "outcome", "") != "failed":
                return failure_cause, tooltip_msg, failed_summary_report
            nodeid = getattr(report, "nodeid", None)
            error_info = self._error_summaries.get(nodeid, {}) if nodeid else {}
            cause = error_info.get("error_cause")
            msg = error_info.get("error_message", "")
            if cause:
                failure_cause = cause
                tooltip_msg = msg
            else:
                orig_text = getattr(report, "_orig_longrepr_text", None)
                longrepr_str = str(getattr(report, "longrepr", ""))
                raw_msg = orig_text or longrepr_str
                if raw_msg:
                    failure_cause = self._classify_error_cause(raw_msg)
                    tooltip_msg = raw_msg.splitlines()[0][:500]
            # Failed summary report
            error_message = error_info.get("error_message", "")
            if error_message:
                display_msg = (
                    error_message[:150] + "..."
                    if len(error_message) > 150
                    else error_message
                )
                failed_summary_report = display_msg
            elif raw_msg:
                first_line = (
                    raw_msg.splitlines()[0][:150] if raw_msg.splitlines() else ""
                )
                failed_summary_report = (
                    first_line + "..." if len(first_line) == 150 else first_line
                )

            return failure_cause, tooltip_msg, failed_summary_report

        if cells:
            cells.pop()
        img_cell = self._attach_screenshot_to_report(report)
        cells.insert(2, f"<td>{img_cell}</td>")
        failure_cause, tooltip_msg, failed_summary_report = get_error_details(report)
        cells.insert(
            3,
            f"<td title='{html.escape(tooltip_msg)}' "
            f"style='color: red;'>{html.escape(str(failure_cause))}</td>",
        )
        cells.insert(
            4,
            f"<td title='{html.escape(failed_summary_report)}' "
            f"style='color: orange; max-width: 300px; "
            f"word-wrap: break-word; overflow-wrap: break-word;'>"
            f"{html.escape(str(failed_summary_report))}</td>",
        )
        start_time = getattr(report, "start_time", "-")
        formatted_start = self.format_time_if_needed(start_time)
        cells.insert(5, f"<td>{html.escape(str(formatted_start))}</td>")
