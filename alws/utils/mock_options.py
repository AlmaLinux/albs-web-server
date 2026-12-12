"""
Checks of the mock options a user sets for a build.

The build node puts these options into the mock configuration, which is
Python code, and passes the definitions to rpm as macros. So a value may
hold neither something that breaks out of a quoted string nor a macro that
runs code or expands text once more: a definition may only refer to other
macros by name.
"""

import logging
import re
import typing

logger = logging.getLogger(__name__)

__all__ = [
    'MOCK_OPTIONS_KEYS',
    'check_definition',
    'check_mock_options',
    'filter_mock_options',
]

MOCK_OPTIONS_KEYS = frozenset((
    'definitions',
    'module_enable',
    'target_arch',
    'with',
    'without',
    'yum_exclude',
))

# package names and globs, e.g. "kernel*", "kernel-[0-9]*"
# or "python3-foo.x86_64"
_YUM_EXCLUDE_RE = re.compile(r'^[A-Za-z0-9_.+*?@:\[\]-]+$')
# "name", "name:stream" or "name:stream/profile"
_MODULE_RE = re.compile(
    r'^[A-Za-z0-9_.+-]+(:[A-Za-z0-9_.+-]+)?(/[A-Za-z0-9_.+-]+)?$'
)
# --with/--without become the macro names _with_<name>/_without_<name>
_BCOND_RE = re.compile(r'^[A-Za-z0-9_]+$')
_TARGET_ARCH_RE = re.compile(r'^[A-Za-z0-9_]+$')
_MACRO_NAME_RE = re.compile(r'^%?[A-Za-z_][A-Za-z0-9_]*$')
_NAME_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
# builtin macros of rpm 4.14 to 4.19: some run code (lua), expand text once
# more (expand, global, define) or read files (load, uncompress); none is
# needed to refer to a macro
_BUILTIN_MACROS = frozenset((
    'F', 'P', 'S', 'basename', 'define', 'dirname', 'dnl', 'dump', 'echo',
    'error', 'eval', 'exists', 'expand', 'expr', 'getconfdir', 'getenv',
    'getncpus', 'global', 'len', 'load', 'lower', 'lua', 'macrobody',
    'quote', 'reverse', 'rpmversion', 'shescape', 'shrink', 'suffix',
    'trace', 'u2p', 'uncompress', 'undefine', 'upper', 'url2path',
    'verbose', 'warn',
))
# characters that can break out of the quoted strings the build node
# writes the values into
_FORBIDDEN_CHARS = ('"', "'", '\\', '\n', '\r', '\0')
# mock renders its configuration, which takes the definitions, as Jinja2
# templates on the build node itself
_TEMPLATE_RE = re.compile(r'\{\{|\{%|\{#')
_MAX_LENGTH = 1024


def _macro_name(value: str, start: int, what: str) -> int:
    """
    Checks the macro name at start, returns where it ends.
    """
    match = _NAME_RE.match(value, start)
    if not match or match.group() in _BUILTIN_MACROS:
        raise ValueError(
            f'{what} may only refer to macros by name, as %{{name}}, '
            '%{?name} or %{?name:text}; builtin macros, %name without '
            'braces and %(, %[, %% are not allowed'
        )
    return match.end()


def _check_macros(value: str, what: str, start: int = 0,
                  nested: bool = False) -> int:
    """
    Checks that every macro in the value is a reference to a macro by name:
    %{name}, %{?name}, %{!?name}, or %{?name:text} and %{!?name:text} whose
    text is checked the same way. Returns where the text ends, at the
    closing brace of a conditional.

    A reference without braces, %name, is refused: rpm passes the rest of
    the line to a parametric macro as its arguments, and macros such as
    %defined build a macro name from them and expand it again.
    """
    pos = start
    while pos < len(value):
        char = value[pos]
        if char == '}' and nested:
            return pos
        if char != '%':
            pos += 1
            continue
        pos += 1
        if not value.startswith('{', pos):
            _macro_name(value, len(value), what)
        else:
            pos += 1
            conditional = False
            if value.startswith('!?', pos):
                pos, conditional = pos + 2, True
            elif value.startswith('?', pos):
                pos, conditional = pos + 1, True
            pos = _macro_name(value, pos, what)
            if conditional and value.startswith(':', pos):
                pos = _check_macros(value, what, pos + 1, nested=True)
            if not value.startswith('}', pos):
                raise ValueError(f'{what} has an unclosed or invalid macro')
            pos += 1
    if nested:
        raise ValueError(f'{what} has an unclosed or invalid macro')
    return pos


def _check_text(value: str, what: str):
    if len(value) > _MAX_LENGTH:
        raise ValueError(f'{what} is longer than {_MAX_LENGTH} characters')
    if any(char in value for char in _FORBIDDEN_CHARS):
        raise ValueError(
            f'{what} must not contain quotes, backslashes or line breaks'
        )
    _check_macros(value, what)
    if _TEMPLATE_RE.search(value):
        raise ValueError(f'{what} must not contain {{{{, {{% or {{#')


def check_definition(name: typing.Any, value: typing.Any) -> str:
    """
    Raises ValueError if the macro definition isn't safe,
    returns its value as a string.
    """
    if (
        not isinstance(name, str)
        or not _MACRO_NAME_RE.fullmatch(name)
        or name.lstrip('%') in _BUILTIN_MACROS
    ):
        raise ValueError(f'Macro name {name!r} is not a valid macro name')
    if value is None or value == '':
        # the frontend sends a macro whose value is left empty as null, and
        # rpm refuses a macro with an empty body
        value = '%{nil}'
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f'Value of macro {name} must be a string')
    value = str(value)
    _check_text(value, f'Value of macro {name}')
    return value


def _as_list(key: str, value: typing.Any) -> typing.List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(
        isinstance(item, str) for item in value
    ):
        raise ValueError(f'{key} must be a list of strings')
    return value


def _check_items(key: str, value: typing.Any, regex: re.Pattern):
    items = _as_list(key, value)
    for item in items:
        if not regex.fullmatch(item):
            raise ValueError(f'{key} contains a disallowed value: {item!r}')
    return items


def check_mock_options(
    options: typing.Optional[typing.Dict[str, typing.Any]],
) -> typing.Optional[typing.Dict[str, typing.Any]]:
    """
    Returns the known mock options if every value is safe, otherwise raises
    ValueError.

    Unknown keys are dropped: the build node ignores them, and the frontend
    may send what isn't an option at all, e.g. a serialized DOM event.
    """
    if options is None:
        return None
    if not isinstance(options, dict):
        raise ValueError('mock_options must be an object')
    unknown = sorted(set(options) - MOCK_OPTIONS_KEYS)
    if unknown:
        logger.warning('Unknown mock options are dropped: %s', unknown)
    result = {}
    for key, value in options.items():
        if key not in MOCK_OPTIONS_KEYS:
            continue
        if value is None:
            result[key] = value
        elif key == 'definitions':
            if not isinstance(value, dict):
                raise ValueError('definitions must be an object')
            result[key] = {
                name: check_definition(name, macro_value)
                for name, macro_value in value.items()
            }
        elif key == 'yum_exclude':
            result[key] = _check_items(key, value, _YUM_EXCLUDE_RE)
        elif key == 'module_enable':
            # a single module becomes a list of one, the build planner
            # extends the list with the modules of the task refs
            result[key] = _check_items(key, value, _MODULE_RE)
        elif key in ('with', 'without'):
            result[key] = _check_items(key, value, _BCOND_RE)
        elif key == 'target_arch':
            if not isinstance(value, str) or not (
                value == '' or _TARGET_ARCH_RE.fullmatch(value)
            ):
                raise ValueError(f'target_arch {value!r} is not an arch')
            result[key] = value
    return result


def filter_mock_options(
    options: typing.Optional[typing.Dict[str, typing.Any]],
) -> typing.Dict[str, typing.Any]:
    """
    Returns the known mock options with every unsafe value left out.

    For options that reach a build node without having been checked on
    build creation: stored before the check existed, or made from the
    build options of a module's modules.yaml.
    """
    if not isinstance(options, dict):
        return {}
    result = {}
    for key, value in options.items():
        if key not in MOCK_OPTIONS_KEYS or value is None:
            continue
        if key == 'definitions':
            if not isinstance(value, dict):
                logger.warning('Mock definitions dropped: %r', value)
                continue
            definitions = {}
            for name, macro_value in value.items():
                try:
                    definitions[name] = check_definition(name, macro_value)
                except ValueError as error:
                    logger.warning('Mock definition dropped: %s', error)
            result[key] = definitions
            continue
        if key == 'target_arch':
            try:
                result.update(check_mock_options({key: value}))
            except ValueError as error:
                logger.warning('Mock option dropped: %s', error)
            continue
        items = [value] if isinstance(value, str) else value
        if not isinstance(items, list):
            logger.warning('Mock option %s dropped: %r', key, value)
            continue
        kept = []
        for item in items:
            try:
                kept.extend(check_mock_options({key: [item]})[key])
            except ValueError as error:
                logger.warning('Mock option value dropped: %s', error)
        result[key] = kept
    return result
