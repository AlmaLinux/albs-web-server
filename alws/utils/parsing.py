import re
import typing

import hawkey
from tap import parser

from alws.constants import TestCaseStatus

__all__ = [
    'clean_release',
    'get_clean_distr_name',
    'get_source_srpm_name',
    'parse_evr',
    'parse_git_ref',
    'parse_rpm_nevra',
    'parse_tap_output',
    'tap_set_status',
    'slice_list',
]


def parse_evr(evr: str) -> typing.Tuple[int, str, str]:
    """Split an ``epoch:version-release`` string into its components.

    Leverages ``hawkey.split_nevra`` by wrapping the evr in a synthetic
    ``<name>-<evr>.<arch>`` envelope so the same parser used elsewhere in the
    codebase handles the edge cases (missing epoch, module suffix, etc.).
    Returns ``(epoch, version, release)`` with ``epoch`` as an int (defaulting
    to ``0`` when unset in the input).
    """
    nevra = hawkey.split_nevra(f"pkg-{evr}.noarch")
    return nevra.epoch, nevra.version, nevra.release


def slice_list(
    source_list: list,
    max_len: int,
) -> typing.Generator[typing.List[str], None, None]:
    return (
        source_list[i : i + max_len]
        for i in range(0, len(source_list), max_len)
    )


def clean_release(
    release: str, keep_alma_suffix: typing.Optional[bool] = False
) -> str:
    if not keep_alma_suffix:
        release = re.sub(r'\.alma.*$', '', release)
    latest = None
    raw_res = re.search(r'\.module.*', release)
    if raw_res:
        raw_part = raw_res.group()
        latest = re.search(r'\.\d*$', raw_part)
    result = re.sub(r'\.module.*', '', release)
    if latest is not None:
        result += latest.group()
    return result


def get_clean_distr_name(distr_name: str) -> str:
    clean_distr_name = (
        re.search(
            r'^(?P<dist_name>[^\d]*)',
            distr_name,
            re.IGNORECASE,
        )
        .groupdict()
        .get('dist_name', '')
    )
    return clean_distr_name.strip('-')


def parse_git_ref(pattern: str, git_ref: str):
    re_pattern = re.compile(pattern)
    match = re_pattern.search(git_ref)
    if match:
        return match.groups()[-1]
    else:
        return


def parse_rpm_nevra(rpm_name: str):
    clean_rpm_name = re.sub('.rpm$', '', rpm_name)
    hawkey_nevra = hawkey.split_nevra(clean_rpm_name)
    return hawkey_nevra


def get_source_srpm_name(
    source_rpm: typing.Optional[str],
) -> typing.Optional[str]:
    # errata packages keep the name of their source package, e.g. "bind"
    # for bind-9.18.33-15.el10_2.10.src.rpm, as
    # alws.crud.errata.get_matching_albs_packages() gets it from the
    # rpm_sourcerpm field of the package in Pulp
    if not source_rpm:
        return None
    try:
        return parse_rpm_nevra(source_rpm).name or None
    except hawkey.ValueException:
        # not a name of an RPM file, so the source package is unknown
        return None


def parse_tap_output(text: bytes) -> list:
    """
    Parses TAP test output and returns list of TAP-formatted entities.
    Returns list of dicts with detailed status report for each test in file.

    Parameters
    ----------
    text : bytes
        Test output

    Returns
    -------
    list

    """
    try:
        text = text.decode('utf8')
    except UnicodeDecodeError:
        text = text.decode('utf8', 'replace')
    prepared_text = text.replace("\r\n", "\n")
    tap_parser = parser.Parser()
    try:
        raw_data = list(tap_parser.parse_text(prepared_text))
    except Exception:
        return []

    def get_diagnostic(tap_item):
        diagnostics = []
        index = raw_data.index(tap_item) + 1
        while (
            index < len(raw_data) and raw_data[index].category == "diagnostic"
        ):
            diagnostics.append(raw_data[index].text)
            index += 1
        return u"\n".join(diagnostics)

    tap_output = []
    if any([item.category != "unknown" for item in raw_data]):
        for test_result in raw_data:
            if test_result.category == "test":
                test_case = {}
                test_name = test_result.description
                if not test_name:
                    test_name = test_result.directive.text
                test_case["test_name"] = test_name
                if test_result.todo:
                    test_case["status"] = TestCaseStatus.TODO
                elif test_result.skip:
                    test_case["status"] = TestCaseStatus.SKIPPED
                elif test_result.ok:
                    test_case["status"] = TestCaseStatus.DONE
                else:
                    test_case["status"] = TestCaseStatus.FAILED
                test_case["diagnostic"] = get_diagnostic(test_result)
                tap_output.append(test_case)
            else:
                continue
    return tap_output


def tap_set_status(tap_results):
    """
    Set status for test TAP logs

    Parameters
    ----------
    tap_results : list of dicts
        Results of testing TAP parsing
    Returns
    -------
    bool
        True if all tests have passed, False otherwise

    """
    conditions = [
        item["status"] == TestCaseStatus.FAILED for item in tap_results
    ]
    return False if any(conditions) else True
