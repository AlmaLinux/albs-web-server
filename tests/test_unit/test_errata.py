import datetime
from contextlib import nullcontext as does_not_raise

import pytest
from pydantic import ValidationError

from alws.models import NewErrataPackage
from alws.schemas.errata_schema import BaseErrataRecord
from alws.utils.errata import (
    ERRATUM_ID_MAX_LENGTH,
    debrand_affected_cpe_list,
    debrand_comment,
    debrand_description_and_title,
    debrand_id,
    debrand_reference,
    dump_errata_to_html,
    errata_page_file_name,
    generate_errata_page,
    is_errata_package_matched,
    render_copyright,
)


@pytest.mark.parametrize(
    "original_value, expected_value, exception",
    [
        pytest.param(
            "oval:com.redhat.rhsa:tst:20231659022",
            "oval:org.almalinux.alsa:tst:20231659022",
            does_not_raise(),
            id="oval_id_0",
        ),
        pytest.param(
            "oval:com.redhat.rhsa:tst:20231659020",
            "oval:org.almalinux.alsa:tst:20231659020",
            does_not_raise(),
            id="oval_id_1",
        ),
        pytest.param(
            "oval:com.redhat.rhsa:obj:20231659007",
            "oval:org.almalinux.alsa:obj:20231659007",
            does_not_raise(),
            id="oval_id_2",
        ),
        pytest.param(
            "oval:com.redhat.rhsa:ste:20231659003",
            "oval:org.almalinux.alsa:ste:20231659003",
            does_not_raise(),
            id="oval_id_3",
        ),
        pytest.param(
            "oval:com.redhat.exc_test:ste:20231659003",
            "",
            pytest.raises(
                ValueError,
                match=r"^invalid OVAL identifier: .+",
            ),
            id="wrong_oval_id_0",
        ),
    ],
)
def test_debrand_oval_id(
    original_value,
    expected_value,
    exception,
):
    message = "Cannot debrand oval ID"
    with exception:
        assert debrand_id(original_value) == expected_value, message


@pytest.mark.parametrize(
    "ref, distro_version, expected_value",
    [
        pytest.param(
            {
                "id": "RHSA-2023:1659",
                "source": "RHSA",
                "url": "https://access.redhat.com/errata/RHSA-2023:1659",
            },
            "8",
            {
                "id": "ALSA-2023:1659",
                "source": "ALSA",
                "url": "https://errata.almalinux.org/8/ALSA-2023-1659.html",
            },
            id="errata_ref_0",
        ),
        pytest.param(
            {
                "id": "CVE-2022-2526",
                "source": "CVE",
                "url": "https://access.redhat.com/security/cve/CVE-2022-2526",
            },
            "8",
            {
                "id": "CVE-2022-2526",
                "source": "CVE",
                "url": "https://access.redhat.com/security/cve/CVE-2022-2526",
            },
            id="cve_ref_0",
        ),
        pytest.param(
            {
                "id": "ALSA-2022:5163",
                "source": "SELF_REF",
                "url": "https://errata.almalinux.org/8/ALSA-2022-5163.html",
            },
            "8",
            {
                "id": "ALSA-2022:5163",
                "source": "ALSA",
                "url": "https://errata.almalinux.org/8/ALSA-2022-5163.html",
            },
            id="self_ref_0",
        ),
    ],
)
def test_debrand_errata_reference(
    ref,
    distro_version,
    expected_value,
):
    message = "Cannot debrand errata reference"
    assert debrand_reference(ref, distro_version) == expected_value, message


@pytest.mark.parametrize(
    "comment, distro_version, expected_value",
    [
        pytest.param(
            "Red Hat Enterprise Linux must be installed",
            "8",
            "AlmaLinux must be installed",
            id="comment_0",
        ),
        pytest.param(
            "kernel is signed with Red Hat redhatrelease2 key",
            "8",
            "kernel is signed with AlmaLinux OS 8 key",
            id="comment_1",
        ),
        pytest.param(
            "kernel is signed with CentOS 8 key",
            "8",
            "kernel is signed with AlmaLinux OS 8 key",
            id="comment_2",
        ),
    ],
)
def test_debrand_oval_comment(
    comment,
    distro_version,
    expected_value,
):
    message = "Cannot debrand oval comment"
    assert debrand_comment(comment, distro_version) == expected_value, message


@pytest.mark.parametrize(
    "original_value, expected_value",
    [
        pytest.param(
            "RHSA-2023:1659: kpatch-patch security update (Important)",
            "ALSA-2023:1659: kpatch-patch security update (Important)",
            id="title_0",
        ),
        pytest.param(
            """
            Bug Fix(es) and Enhancement(s):
                * Update .NET 6.0 to SDK 6.0.107 and Runtime 6.0.7
                [rhel-8.6.0.z] (BZ#2105397)
            """,
            """
            Bug Fix(es) and Enhancement(s):
                * Update .NET 6.0 to SDK 6.0.107 and Runtime 6.0.7
                [rhel-8.6.0.z] (BZ#2105397)
            """,
            id="description_0",
        ),
        pytest.param(
            """
            Bug Fix(es):
                * [rhel8-rt] BUG: using __this_cpu_add() in preemptible
                [00000000] - caller is __mod_memcg_lruvec_state+0x69/0x1c0
                (BZ#2122600)
                * The latest RHEL 8.6.z4 kernel changes need to be merged
                into the RT source tree to keep source parity between
                the two kernels. (BZ#2125396)
            """,
            """
            Bug Fix(es):
                * [almalinux8-rt] BUG: using __this_cpu_add() in preemptible
                [00000000] - caller is __mod_memcg_lruvec_state+0x69/0x1c0
                (BZ#2122600)
                * The latest AlmaLinux 8.6.z4 kernel changes need to be merged
                into the RT source tree to keep source parity between
                the two kernels. (BZ#2125396)
            """,
            id="description_1",
        ),
        pytest.param(
            """
            For detailed information on changes in this release,
            see the Red Hat Enterprise Linux 8.1 Release Notes linked
            """,
            """
            For detailed information on changes in this release,
            see the AlmaLinux 8.1 Release Notes linked
            """,
            id="description_2",
        ),
        pytest.param(
            """
            For details on how to apply this update, which includes the changes
            described in this advisory, refer to: <https://access.redhat.com/articles/11258>
            Security Fix(es):

              * qemu-img can't create a qcow2 overlay with 'data_file' feature on top of a file without destroying the original image [rhel-9.8.z] (JIRA:RHEL-164549)
              * See access.redhat.com/security/updates/classification for RHEL details
            """,
            """
            For details on how to apply this update, which includes the changes
            described in this advisory, refer to: <https://access.redhat.com/articles/11258>
            Security Fix(es):

              * qemu-img can't create a qcow2 overlay with 'data_file' feature on top of a file without destroying the original image [rhel-9.8.z] (JIRA:RHEL-164549)
              * See access.redhat.com/security/updates/classification for AlmaLinux details
            """,
            id="description_urls_and_jira_ids",
        ),
        pytest.param(
            """
            * use -Dcom.redhat.fips=false (RHEL-118777, RHEL-118778)
            * D-Bus interface com.redhat.RHSM1 allows local privilege escalation
            * containers-common is missing RPM-GPG-KEY-redhat-beta
            * podman pull registry.redhat.io/rhel9/toolbox
            * An update for redhat-rpm-config is now available
            * [grafana / rhel-10.2.z] Remove Lua ExclusiveArch macro
            * [RHEL-9.8.z]: Update the mlx5 drivers, Unable to boot RHEL-8.6
            """,
            """
            * use -Dcom.redhat.fips=false (RHEL-118777, RHEL-118778)
            * D-Bus interface com.redhat.RHSM1 allows local privilege escalation
            * containers-common is missing RPM-GPG-KEY-redhat-beta
            * podman pull registry.redhat.io/rhel9/toolbox
            * An update for redhat-rpm-config is now available
            * [grafana / rhel-10.2.z] Remove Lua ExclusiveArch macro
            * [RHEL-9.8.z]: Update the mlx5 drivers, Unable to boot AlmaLinux-8.6
            """,
            id="description_identifiers",
        ),
        pytest.param(
            "module is now available for Red Hat Enterprise Linux 8.\n\n"
            "Red Hat Product Security has rated this update. "
            "In Red Hat Enterprise Linux 8 and Red Hat Enterprise Linux 9 "
            "systems, see the Red Hat Enterprise Linux 9 Release Notes",
            "module is now available for AlmaLinux 8.\n\n"
            "Red Hat Product Security has rated this update. "
            "In AlmaLinux 8 and AlmaLinux 9 "
            "systems, see the AlmaLinux 9 Release Notes",
            id="description_versions",
        ),
        pytest.param(
            "An update for httpd is now available for Red Hat Enterprise "
            "Linux 8, Red Hat Enterprise Linux 8.4 Extended Update Support "
            "and Red Hat Enterprise Linux 8.2 Update Services for\n"
            "SAP Solutions. The Red Hat build of OpenJDK packages rely on "
            "Red Hat Satellite and the Red Hat Customer Portal. "
            "The Red Hat support for this package is limited. "
            "Corosync provides C APIs for Red Hat cluster software.",
            "An update for httpd is now available for AlmaLinux 8, "
            "Red Hat Enterprise Linux 8.4 Extended Update Support "
            "and Red Hat Enterprise Linux 8.2 Update Services for\n"
            "SAP Solutions. The Red Hat build of OpenJDK packages rely on "
            "Red Hat Satellite and the Red Hat Customer Portal. "
            "The Red Hat support for this package is limited. "
            "Corosync provides C APIs for AlmaLinux cluster software.",
            id="description_products",
        ),
    ],
)
def test_debrand_errata_description_and_title(
    original_value,
    expected_value,
):
    message = "Cannot debrand errata description or title"
    assert (
        debrand_description_and_title(original_value) == expected_value
    ), message


@pytest.mark.parametrize(
    "cpe_list, distro_version, expected_value",
    [
        pytest.param(
            [
                "cpe:/a:redhat:enterprise_linux:8",
                "cpe:/a:redhat:enterprise_linux:8::appstream",
                "cpe:/a:redhat:enterprise_linux:8::crb",
                "cpe:/a:redhat:enterprise_linux:8::nfv",
            ],
            "8",
            [
                "cpe:/a:almalinux:almalinux:8",
                "cpe:/a:almalinux:almalinux:8::appstream",
                "cpe:/a:almalinux:almalinux:8::powertools",
                "cpe:/a:almalinux:almalinux:8::nfv",
            ],
            id="cpe_for_8_version_0",
        ),
        pytest.param(
            [
                "cpe:/a:redhat:enterprise_linux:9",
                "cpe:/a:redhat:enterprise_linux:9::appstream",
                "cpe:/a:redhat:enterprise_linux:9::crb",
                "cpe:/a:redhat:enterprise_linux:9::nfv",
            ],
            "9",
            [
                "cpe:/a:almalinux:almalinux:9",
                "cpe:/a:almalinux:almalinux:9::appstream",
                "cpe:/a:almalinux:almalinux:9::crb",
                "cpe:/a:almalinux:almalinux:9::nfv",
            ],
            id="cpe_for_9_version_0",
        ),
    ],
)
def test_debrand_oval_affected_cpe_list(
    cpe_list,
    distro_version,
    expected_value,
):
    message = "Cannot debrand oval affected cpe list"
    assert (
        debrand_affected_cpe_list(cpe_list, distro_version) == expected_value
    ), message


@pytest.mark.parametrize(
    "package, expected",
    [
        pytest.param(
            {
                "name": "chan",
                "version": "0.0.4",
                "release": "3.el8",
                "arch": "x86_64",
            },
            True,
            id="same_nvra",
        ),
        pytest.param(
            {
                "name": "chan",
                "version": "0.0.4",
                "release": "3.el8.alma.1",
                "arch": "x86_64",
            },
            True,
            id="alma_suffix",
        ),
        pytest.param(
            {
                "name": "chan",
                "version": "0.0.4",
                "release": "3.el8",
                "arch": "noarch",
            },
            True,
            id="noarch",
        ),
        pytest.param(
            {
                "name": "chan",
                "version": "0.0.4",
                "release": "3.el8",
                "arch": "i686",
            },
            False,
            id="other_arch",
        ),
        pytest.param(
            {
                "name": "chan",
                "version": "0.0.4",
                "release": "4.el8",
                "arch": "x86_64",
            },
            False,
            id="other_release",
        ),
        pytest.param(
            {
                "name": "chan-devel",
                "version": "0.0.4",
                "release": "3.el8",
                "arch": "x86_64",
            },
            False,
            id="other_name",
        ),
    ],
)
def test_is_errata_package_matched(package, expected):
    errata_package = NewErrataPackage(
        name="chan",
        version="0.0.4",
        release="3.el8",
        epoch=0,
        arch="x86_64",
    )
    assert is_errata_package_matched(errata_package, package) is expected


@pytest.mark.parametrize(
    "copyright, expected",
    [
        pytest.param(
            "Copyright {{ year }} AlmaLinux OS",
            "Copyright {year} AlmaLinux OS",
            id="year",
        ),
        pytest.param(
            "Copyright {{year}} AlmaLinux OS",
            "Copyright {year} AlmaLinux OS",
            id="year_no_spaces",
        ),
        pytest.param(
            "Copyright AlmaLinux OS",
            "Copyright AlmaLinux OS",
            id="no_placeholder",
        ),
        pytest.param(
            "Copyright {{ ''.__class__ }} {% for x in y %}{% endfor %}",
            "Copyright {{ ''.__class__ }} {% for x in y %}{% endfor %}",
            id="not_a_template",
        ),
    ],
)
def test_render_copyright(copyright: str, expected: str):
    year = str(datetime.datetime.utcnow().year)
    assert render_copyright(copyright) == expected.replace("{year}", year)


def make_erratum(updateinfo_id: str = "ALSA-2024:0001", **overrides) -> dict:
    record = {
        "updateinfo_id": updateinfo_id,
        "title": "foo security update",
        "type": "security",
        "severity": "Moderate",
        "description": "Fixes CVE-2024-0001",
        "issued_date": datetime.datetime(2024, 1, 2),
        "updated_date": datetime.datetime(2024, 1, 3),
        "references": [
            {
                "href": "https://errata.almalinux.org/8/ALSA-2024-0001.html",
                "type": "self",
                "id": updateinfo_id,
                "title": updateinfo_id,
            }
        ],
        "pkglist": {
            "name": "AlmaLinux-8",
            "shortname": "AlmaLinux-8",
            "packages": [
                {"arch": "x86_64", "filename": "foo.rpm", "sum": "bb"},
            ],
        },
    }
    record.update(overrides)
    return record


class TestErrataPage:
    def test_errata_text_is_escaped(self):
        page = dump_errata_to_html(
            make_erratum(
                title="<b>foo</b> update",
                description="Fixes <script>alert(1)</script>",
            )
        )
        assert "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
        assert "&lt;b&gt;foo&lt;/b&gt; update" in page
        # The markup of the template itself is kept
        assert '<script src="../assets/jquery.js"' in page
        assert "<strong>Description:</strong>" in page

    def test_only_http_references_are_linked(self):
        references = [
            {
                "href": "https://access.redhat.com/errata/RHSA-2024:0001",
                "type": "rhsa",
                "id": "RHSA-2024:0001",
                "title": "RHSA-2024:0001",
            },
            {
                "href": "javascript:alert(1)",
                "type": "cve",
                "id": "CVE-2024-0001",
                "title": "CVE-2024-0001",
            },
            {
                "href": " JavaScript:alert(2)",
                "type": "cve",
                "id": "CVE-2024-0002",
                "title": "CVE-2024-0002",
            },
            {
                "href": "http://example.com/a\"onclick=\"x",
                "type": "bugzilla",
                "id": "1",
                "title": "1",
            },
        ]
        page = dump_errata_to_html(make_erratum(references=references))
        assert (
            '<a href="https://access.redhat.com/errata/RHSA-2024:0001">'
            in page
        )
        assert "javascript:" not in page.lower()
        assert "CVE-2024-0001" in page
        assert "CVE-2024-0002" in page
        assert '"onclick="' not in page
        assert "http://example.com/a&#34;onclick=&#34;x" in page


@pytest.mark.parametrize(
    "updateinfo_id, file_name",
    [
        ("ALSA-2024:1234", "ALSA-2024-1234.html"),
        ("ALBA-2024:A001", "ALBA-2024-A001.html"),
        ("ALEA-2026:107608", "ALEA-2026-107608.html"),
    ],
)
def test_errata_page_file_name(updateinfo_id: str, file_name: str):
    assert errata_page_file_name(make_erratum(updateinfo_id)) == file_name


@pytest.mark.parametrize(
    "updateinfo_id",
    [
        "../ALSA-2024:1234",
        "ALSA-2024:1234/../../x",
        "/tmp/ALSA-2024:1234",
        "..",
        "ALSA-2024:1234\\..\\x",
        "",
    ],
)
def test_errata_page_outside_errata_dir_is_rejected(tmp_path, updateinfo_id):
    errata_dir = tmp_path / "html"
    errata_dir.mkdir()
    with pytest.raises(ValueError):
        generate_errata_page(make_erratum(updateinfo_id), str(errata_dir))
    assert [p for p in tmp_path.rglob("*") if p != errata_dir] == []


def make_errata_record_payload(errata_id: str) -> dict:
    return {
        "id": errata_id,
        "platform_id": 1,
        "issued_date": "2024-01-02",
        "updated_date": "2024-01-03",
        "title": "foo security update",
        "description": "Fixes CVE-2024-0001",
        "severity": "moderate",
        "references": [],
        "packages": [],
    }


@pytest.mark.parametrize(
    "errata_id",
    [
        "ALSA-2024:1234",
        "RHSA-2022:7822",
        "ALBA-2024:A001",
        "ALSA-2099:A",
        "ALEA-2026:107608",
        pytest.param(
            "ALSA-2024:" + "1" * (ERRATUM_ID_MAX_LENGTH - len("ALSA-2024:")),
            id="max_length",
        ),
    ],
)
def test_errata_record_id_is_accepted(errata_id: str):
    assert BaseErrataRecord(**make_errata_record_payload(errata_id)).id == (
        errata_id
    )


@pytest.mark.parametrize(
    "errata_id",
    [
        "../ALSA-2024:1234",
        "ALSA-2024:1234/../../x",
        "/tmp/ALSA-2024:1234",
        "..",
        "ALSA-2024:1234\\..\\x",
        "",
        pytest.param(
            "ALSA-2024:"
            + "1" * (ERRATUM_ID_MAX_LENGTH + 1 - len("ALSA-2024:")),
            id="max_length_exceeded",
        ),
        pytest.param("ALSA-2024:" + "1" * 300, id="too_long_for_file_name"),
    ],
)
def test_errata_record_id_is_rejected(errata_id: str):
    with pytest.raises(ValidationError, match="Invalid erratum id"):
        BaseErrataRecord(**make_errata_record_payload(errata_id))
