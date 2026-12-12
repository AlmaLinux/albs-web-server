import copy
import datetime
import functools
import itertools
import os
import pathlib
import re
import urllib.parse
from typing import Any, Dict, List, Union

import createrepo_c as cr
import jinja2

from alws.models import (
    ErrataPackage,
    ErrataToALBSPackage,
    NewErrataPackage,
    NewErrataToALBSPackage,
)
from alws.utils.parsing import clean_release

SCHEMA_VERSION = "1.0"
DEBRAND_EXCLUDE_RE = re.compile(
    # URLs
    r"https?://[^\s<>\"']+"
    # hostnames, package names, Java properties, D-Bus names, etc.:
    # access.redhat.com, redhat-rpm-config, com.redhat.fips
    r"|[\w.-]*(?:[-_.]redhat|redhat[-_.])[\w.-]*"
    # Jira IDs: JIRA:RHEL-164549, RHEL-13593
    r"|\bJIRA:[A-Z][A-Z0-9_]*-\d+"
    r"|\bRHEL-\d{3,}\b"
    # release tags: rhel-10.2.z, rhel-8.6.0.z, RHEL-9.8.z
    r"|\brhel-\d+(?:\.(?:\d+|z\d*))*"
    r"|\bRHEL-\d+(?:\.\d+)*\.z\d*"
    # Red Hat products and services: Red Hat Product Security,
    # Red Hat build of OpenJDK, Red Hat Enterprise Linux 8.4 EUS
    r"|(?i:\bred\s?hat\s+(?:"
    r"product\s+security|(?:network\s+)?satellite|network"
    r"|identity\s+management|certificate\s+system|openjdk|builds?\s+of"
    r"|openshift|enterprise\s+virtualization|quay|customer\s+portal"
    r"|knowledgebase|security\s+bulletin|container\s+registry"
    r"|entitlement\s+platform|(?:scope\s+of\s+)?support"
    r")\b)"
    r"|(?i:\bred\s?hat\s+enterprise\s+linux(?:\s+\d+(?:\.\d+)*)?,?\s+(?:"
    r"(?:telco\s+)?extended\s+update\s+support"
    r"|advanced\s+(?:mission\s+critical\s+)?update\s+support"
    r"|update\s+services\s+for\s+sap\s+solutions"
    r"|extended\s+life\s?cycle\s+support"
    r")\b)"
)


def get_nevra(
    pkg: Union[
        ErrataPackage,
        ErrataToALBSPackage,
        NewErrataPackage,
        NewErrataToALBSPackage,
    ],
    arch: str = None,
    clean: bool = True,
) -> str:
    # we should clean release before compare,
    # because in ErrataPackage can be "raw" release part
    release = clean_release(pkg.release) if clean else pkg.release
    # we can use here ErrataPackage arch instead of ErrataToALBSPackage arch,
    # because we match noarches with specific arches.
    # see alws.crud.errata.load_platform_packages()
    pkg_arch = arch if arch else pkg.arch
    return f"{pkg.epoch}:{pkg.name}-{pkg.version}-{release}.{pkg_arch}"


def is_errata_package_matched(
    errata_package: Union[ErrataPackage, NewErrataPackage],
    package: Dict[str, Any],
) -> bool:
    # package is a release plan package, the comparison follows
    # alws.crud.errata.get_matching_albs_packages()
    return (
        package["name"] == errata_package.name
        and package["version"] == errata_package.version
        and clean_release(package["release"])
        == clean_release(errata_package.release)
        and package["arch"] in (errata_package.arch, "noarch")
    )


def clean_errata_title(title: str, severity: str = "") -> str:
    # default title looks like this:
    # ALSA-2022:5564: kernel security and enhancement update (Important)
    # Important: kernel security and enhancement update
    #
    # We're trying to remove ALSA-... and (Important) part from it.
    title = re.sub(r"^AL.{2}-\d+:\d+:\s+", "", title)
    title = re.sub(r"\s+\(.*\)$", "", title)
    title = re.sub(rf"^{severity}:\s+", "", title, flags=re.IGNORECASE)
    return title.strip()


def get_oval_title(title: str, id_: str, severity: str) -> str:
    capitalized_severity = severity.lower().capitalize()
    title = clean_errata_title(title)
    return f"{id_}: {title} ({capitalized_severity})"


def get_verbose_errata_title(title: str, severity: str) -> str:
    capitalized_severity = severity.lower().capitalize()
    title = clean_errata_title(title)
    if not title.startswith(
        f"{capitalized_severity}:"
    ) and capitalized_severity not in ("", "None"):
        title = f"{capitalized_severity}: {title}"
    return title


COPYRIGHT_YEAR_RE = re.compile(r"\{\{\s*year\s*\}\}")


def render_copyright(copyright: str) -> str:
    """
    Fill in the current year in the copyright of a platform.

    The copyright is not rendered as a template: `{{ year }}` is the only
    placeholder it supports, and any other text is kept as it is.
    """
    return COPYRIGHT_YEAR_RE.sub(
        str(datetime.datetime.utcnow().year), copyright
    )


def debrand_id(rec_id: str) -> str:
    """
    De-brands an RHEL element identifier.
    Args:
        rec_id: OVAL element identifier.
    Returns:
        De-branded OVAL element identifier.
    """
    re_rslt = re.search(
        r"^oval:(?P<org>[-.\w]+?)\."
        r"(?P<advisory>(rh|al)[bes]a):"
        r"(?P<rec_type>[a-z]+):(?P<idx>\d+)$",
        rec_id,
    )
    if not re_rslt:
        raise ValueError(f"invalid OVAL identifier: {rec_id}")
    data = re_rslt.groupdict()
    org = "org.almalinux"
    adv = f'al{data["advisory"][2:]}'
    return f'oval:{org}.{adv}:{data["rec_type"]}:{data["idx"]}'


def debrand_affected_cpe_list(cpe_list: List[str], distro_version) -> List[str]:
    new_list = []
    for cpe in cpe_list:
        cpe = cpe.replace("redhat:enterprise_linux", "almalinux:almalinux")
        if distro_version == "8":
            cpe = cpe.replace("crb", "powertools")
        new_list.append(cpe)
    return new_list


def debrand_reference(ref: dict, distro_version: str) -> dict:
    match = re.search(r"([A-Z]+)-(\d+):(\d+)", ref["id"])
    if not match:
        return ref
    prefix, year, _id = match.groups()
    prefix = re.sub(r"^RH", "AL", prefix)
    suffix = f"{prefix}-{year}-{_id}.html"
    return {
        "id": f"{prefix}-{year}:{_id}",
        "url": f"https://errata.almalinux.org/{distro_version}/{suffix}",
        "source": "ALSA",
    }


def debrand_comment(comment: str, distro_version: str) -> str:
    comment = re.sub(
        r"is signed with (Red Hat|CentOS) .*? key",
        f"is signed with AlmaLinux OS {distro_version} key",
        comment,
    )
    comment = comment.replace(
        "Red Hat Enterprise Linux must be installed",
        "AlmaLinux must be installed",
    )
    comment = comment.replace(
        f"Red Hat Enterprise Linux {distro_version} is installed",
        f"AlmaLinux {distro_version} is installed",
    )
    return comment


def debrand_description_and_title(string: str) -> str:
    regex_patterns = (
        (
            r"(?is)Red\s?hat(\s+Enterprise\s+Linux(?P<ver>\s+\d+(\.\d+)*)?)?",
            r"AlmaLinux\g<ver>",
        ),
        (r"^RH", "AL"),
        (r"RHEL", "AlmaLinux"),
        (r"\[rhel", "[almalinux"),
        (r'\(rhel', '(almalinux'),
        (r'connect to rhel server', 'connect to almalinux server'),
        (r'kvm-rhel8.3', 'kvm-almalinux8.3'),
        ('rhel9.2', 'almalinux9.2'),
        ('rhel 8.4', 'almalinux 8.4'),
    )
    # URLs, identifiers and upstream Jira IDs must stay intact,
    # so we hide them behind placeholders while debranding
    preserved = []

    def preserve(match: re.Match) -> str:
        preserved.append(match.group(0))
        return f"\x00{len(preserved) - 1}\x00"

    string = DEBRAND_EXCLUDE_RE.sub(preserve, string)
    for pattern, repl in regex_patterns:
        string = re.sub(pattern, repl, string)
    return re.sub(
        r"\x00(\d+)\x00",
        lambda match: preserved[int(match.group(1))],
        string,
    )


def find_metadata(repodata_dir, key) -> str:
    repomd = cr.Repomd(os.path.join(repodata_dir, "repomd.xml"))
    path = next(
        (item.location_href for item in repomd.records if item.type == key),
        None,
    )
    return os.path.join(repodata_dir, os.path.basename(path)) if path else None


def iter_updateinfo(filename: str):
    updateinfo = cr.UpdateInfo()
    cr.xml_parse_updateinfo(filename, updateinfo)
    for update in updateinfo.updates:
        yield update


def extract_errata_metadata(update: cr.UpdateInfo) -> dict:
    pkglist = {}
    for item in update.collections:
        pkglist = {
            "name": item.name,
            "shortname": item.shortname,
            "packages": [],
        }
        if item.module:
            pkglist["module"] = {
                "stream": item.module.stream,
                "name": item.module.name,
                "version": item.module.version,
                "arch": item.module.arch,
                "context": item.module.context,
            }
        for collection in item.packages:
            pkglist["packages"].append({
                "src": collection.src,
                "name": collection.name,
                "epoch": collection.epoch,
                "version": collection.version,
                "release": collection.release,
                "arch": collection.arch,
                "filename": collection.filename,
                "sum": collection.sum,
                "sum_type": collection.sum_type,
                "reboot_suggested": collection.reboot_suggested,
            })
    refs = []
    for item in update.references:
        refs.append({
            "href": item.href,
            "type": item.type,
            "id": item.id,
            "title": item.title,
        })
    return {
        "updateinfo_id": update.id,
        "issued_date": update.issued_date,
        "fromstr": update.fromstr,
        "title": update.title,
        "type": update.type,
        "release": update.release,
        "version": update.version,
        "rights": update.rights,
        "solution": update.solution,
        "status": update.status,
        "severity": update.severity,
        "summary": update.summary,
        "pushcount": update.pushcount,
        "updated_date": update.updated_date,
        "pkglist": pkglist,
        "description": update.description,
        "references": refs,
    }


def _get_module_nsvca(module):
    return ":".join([
        module["name"],
        module["stream"],
        module["version"],
        module["context"],
        module["arch"],
    ])


def extract_errata_metadata_modern(update):
    record = {
        "id": update.id,
        "issued_date": int(update.issued_date.timestamp()),
        "updated_date": int(update.updated_date.timestamp()),
        "severity": update.severity,
        "title": update.title,
        "description": update.description,
        "type": update.type,
        "packages": [],
        "modules": [],
        "references": [],
    }
    module_nsvca = None
    for item in update.collections:
        if item.module:
            record["modules"].append({
                "name": item.module.name,
                "arch": item.module.arch,
                "stream": item.module.stream,
                "version": str(item.module.version),
                "context": item.module.context,
            })
            module_nsvca = _get_module_nsvca(record["modules"][-1])
        for pkg in item.packages:
            record["packages"].append({
                "name": pkg.name,
                "epoch": pkg.epoch,
                "version": pkg.version,
                "release": pkg.release,
                "arch": pkg.arch,
                "src": pkg.src,
                "filename": pkg.filename,
                "checksum": pkg.sum,
                "checksum_type": cr.checksum_name_str(pkg.sum_type),
                "reboot_suggested": pkg.reboot_suggested,
            })
            if module_nsvca:
                record["packages"][-1]["module"] = module_nsvca
        for ref in update.references:
            record["references"].append(
                {"id": ref.id, "type": ref.type, "href": ref.href}
            )
    return {"schema_version": SCHEMA_VERSION, "data": [record]}


def merge_errata_records(a, b):
    processed_records = {}
    result = []
    for record in itertools.chain(a, b):
        if record["updateinfo_id"] not in processed_records:
            new_record = copy.deepcopy(record)
            processed_records[new_record["updateinfo_id"]] = new_record
            result.append(new_record)
            continue
        processed_packages = set()
        result_record = processed_records[record["updateinfo_id"]]
        for pkg in result_record["pkglist"]["packages"]:
            processed_packages.add(pkg["sum"])
        for pkg in record["pkglist"]["packages"]:
            if pkg["sum"] in processed_packages:
                continue
            processed_packages.add(pkg["sum"])
            result_record["pkglist"]["packages"].append(pkg)
        processed_references = []
        for ref in result_record["references"]:
            processed_references.append(ref)
        for ref in record["references"]:
            if ref in processed_references:
                continue
            result_record["references"].append(ref)
        # we need this for avoiding unneeded changes in OSV data
        if record["updated_date"] > result_record["updated_date"]:
            result_record["updated_date"] = record["updated_date"]
        if record["issued_date"] < result_record["issued_date"]:
            result_record["issued_date"] = record["issued_date"]
        result_record["references"] = sorted(
            result_record["references"],
            key=lambda x: x["type"],
        )
        result_record["pkglist"]["packages"] = sorted(
            result_record["pkglist"]["packages"],
            key=lambda x: x["sum"],
        )
    return result


def merge_errata_records_modern(a, b):
    processed_records = {}
    result = []
    for record in itertools.chain(a["data"], b["data"]):
        if record["id"] not in processed_records:
            new_record = copy.deepcopy(record)
            processed_records[new_record["id"]] = new_record
            result.append(new_record)
            continue
        processed_packages = set()
        result_record = processed_records[record["id"]]
        for pkg in result_record["packages"]:
            processed_packages.add(pkg["checksum"])
        for pkg in record["packages"]:
            if pkg["checksum"] in processed_packages:
                continue
            processed_packages.add(pkg["checksum"])
            result_record["packages"].append(pkg)
        processed_references = []
        for ref in result_record["references"]:
            processed_references.append(ref)
        for ref in record["references"]:
            if ref in processed_references:
                continue
            result_record["references"].append(ref)
        processed_modules = set()
        for module in result_record["modules"]:
            processed_modules.add(_get_module_nsvca(module))
        for module in record["modules"]:
            nsvca = _get_module_nsvca(module)
            if nsvca in processed_modules:
                continue
            processed_modules.add(nsvca)
            result_record["modules"].append(module)
    return {"schema_version": SCHEMA_VERSION, "data": result}


ERRATA_PAGE_TEMPLATE = (
    pathlib.Path(__file__).absolute().parent
    / "templates"
    / "errata_alma_page.j2"
)


@functools.lru_cache(maxsize=1)
def errata_page_template_source() -> str:
    return ERRATA_PAGE_TEMPLATE.read_text()


def is_http_url(url) -> bool:
    """Whether a URL is safe to link to from an errata page."""
    if not isinstance(url, str):
        return False
    return urllib.parse.urlsplit(url.strip()).scheme.lower() in (
        "http",
        "https",
    )


@functools.lru_cache(maxsize=1)
def _errata_page_template() -> jinja2.Template:
    # Compiled once: the pages of every erratum of a platform are
    # generated in a row
    env = jinja2.Environment(autoescape=True)
    env.tests["http_url"] = is_http_url
    return env.from_string(errata_page_template_source())


# Real ids are around 20 characters long; the cap keeps the names of the
# files named after an id well below the file name limit of 255 bytes
ERRATUM_ID_MAX_LENGTH = 128
# ALSA-2024:1234, ALBA-2024:A001, ALEA-2025:107608, ...
ERRATUM_ID_RE = re.compile(
    rf"[A-Za-z0-9][A-Za-z0-9._:-]{{0,{ERRATUM_ID_MAX_LENGTH - 1}}}"
)


def is_valid_erratum_id(erratum_id) -> bool:
    """
    Whether an erratum id is safe to use in file names: errata pages, OSV
    files, etc. are named after it.
    """
    return isinstance(erratum_id, str) and bool(
        ERRATUM_ID_RE.fullmatch(erratum_id)
    )


def check_erratum_id(erratum_id: str) -> str:
    """
    Return the erratum id as it is, or raise ValueError if it cannot be
    used as a file name, for example if it contains a path separator or
    is longer than ERRATUM_ID_MAX_LENGTH characters.
    """
    if not is_valid_erratum_id(erratum_id):
        raise ValueError(f"Invalid erratum id: {erratum_id!r}")
    return erratum_id


def errata_page_file_name(errata) -> str:
    """
    Return the name of the HTML page of an erratum.

    Raises ValueError if the erratum id cannot be used as a file name,
    for example if it contains a path separator.
    """
    updateinfo_id = check_erratum_id(errata["updateinfo_id"])
    return "{0}.html".format(updateinfo_id.replace(":", "-"))


def dump_errata_to_html(errata):
    # sort package list by arch
    packages = errata["pkglist"]["packages"]
    errata["pkglist"]["packages"] = sorted(packages, key=lambda x: x["arch"])
    return _errata_page_template().render(errata=errata)


def generate_errata_page(errata, errata_dir):
    errata_path = os.path.join(errata_dir, errata_page_file_name(errata))
    with open(errata_path, "wb") as fd:
        fd.write(dump_errata_to_html(errata).encode("utf-8"))
    return errata_path
