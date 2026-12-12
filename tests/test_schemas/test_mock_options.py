import pydantic
import pytest

from alws.schemas.build_node_schema import TaskPlatform
from alws.schemas.build_schema import BuildCreate, BuildTaskRef
from alws.utils.mock_options import check_mock_options

VALID_OPTIONS = {
    'definitions': {
        '_without_python2': '1',
        'dist': '.el8_6',
        'modularitylabel': 'go-toolset:rhel8:8060020220503:b4937e53',
        'foo_dir': '%{_datadir}/foo',
        'jobs': 4,
    },
    'module_enable': ['go-toolset:rhel8', 'go-toolset-devel:rhel8', 'perl'],
    'yum_exclude': [
        'kernel*',
        'kernel-[0-9]*',
        'python3-foo.x86_64',
        'bar-1.2+git',
    ],
    'with': ['python3'],
    'without': ['docs', 'kwallet'],
    'target_arch': 'x86_64',
}

UNSAFE_DEFINITION_VALUES = [
    '%(id)',
    '%( id )',
    '%{lua: os.execute("id")}',
    '%{lua:os.execute(1)}',
    '%{ lua:print(1)}',
    '%{expand:%%(id)}',
    '%{?expand:x}',
    '%{lua os.execute(string.char(105,100))}',
    '%lua os.execute(string.char(105,100))',
    '%{expand %%(id)}',
    '%{ lua print(1)}',
    '%{eval}',
    '%expr 1+1',
    # %global expands its body, which puts %( together from parts
    '%{global:zzz %{basename:a/%}(touch /tmp/pwn)}%{zzz}',
    '%{global zzz %{basename:a/%}(touch /tmp/pwn)}',
    '%global zzz %{yyy}(touch /tmp/pwn)',
    '%define zzz %{yyy}',
    '%{undefine:dist}',
    '%{basename:a/%}',
    '%{?dist:%(id)}',
    '%{!?dist:%{lua:print(1)}}',
    '%{?lua:print(1)}',
    '%{S:1}',
    '%{dist:x}',
    '%1',
    '%-f',
    '%{-f}',
    '%',
    '%{dist',
    '%{?dist:x',
    # a parametric macro takes the rest of the line as arguments, and
    # %defined builds a macro name from them and expands it again
    '%defined lu%{?nil}a:os.execute(string.char(105,100))--',
    '.el9%{?nil:%defined lua:x}x',
    '%_libdir/foo',
    '%[1+1]',
    '%%',
    '1"""\nimport os',
    "1'",
    'a\\nb',
    'line\nbreak',
    'x' * 1025,
    '{{ config_opts }}',
    '{% for x in y %}',
    '{# comment #}',
]


def build_payload(mock_options):
    return {
        'platforms': [{
            'name': 'AlmaLinux-8',
            'arch_list': ['x86_64'],
            'parallel_mode_enabled': True,
        }],
        'tasks': [{
            'url': 'https://git.almalinux.org/rpms/chan.git',
            'git_ref': 'c8',
            'ref_type': 4,
            'mock_options': mock_options,
        }],
        'linked_builds': [],
        'mock_options': mock_options,
        'product_id': 1,
    }


def test_valid_mock_options_are_kept():
    options = check_mock_options(VALID_OPTIONS)
    assert options['definitions']['jobs'] == '4'
    assert options['module_enable'] == VALID_OPTIONS['module_enable']
    assert options['yum_exclude'] == VALID_OPTIONS['yum_exclude']
    BuildCreate(**build_payload(VALID_OPTIONS))


@pytest.mark.parametrize('options', [None, {}, {'definitions': {}}])
def test_empty_mock_options(options):
    BuildCreate(**build_payload(options))


@pytest.mark.parametrize(
    'options',
    [
        {'yum_exclude': ['foo"""\nimport os\nos.system("id")\n"""']},
        {'yum_exclude': ['foo bar']},
        {'yum_exclude': ["foo'"]},
        {'yum_exclude': 'foo;id'},
        {'module_enable': ['perl:5.30"']},
        {'module_enable': ['perl:5.30\nx']},
        {'with': ['foo bar']},
        {'without': ['x"']},
        {'target_arch': 'x86_64"'},
        {'definitions': {'foo"': '1'}},
        {'definitions': {'foo bar': '1'}},
        {'definitions': {'foo\n': '1'}},
        {'with': ['foo\n']},
        {'module_enable': ['perl:5.30\n']},
        {'target_arch': 'x86_64\n'},
        {'yum_exclude': ['kernel\n']},
        {'definitions': {'foo': ['1']}},
        {'definitions': {'foo': True}},
        {'definitions': 'foo'},
    ]
    + [{'definitions': {'foo': value}} for value in UNSAFE_DEFINITION_VALUES],
)
def test_unsafe_mock_options_are_rejected(options):
    with pytest.raises(ValueError):
        check_mock_options(options)
    for model, payload in (
        (BuildCreate, build_payload(options)),
        (
            BuildTaskRef,
            {
                'url': 'https://git.almalinux.org/rpms/chan.git',
                'ref_type': 4,
                'mock_options': options,
            },
        ),
    ):
        with pytest.raises(pydantic.ValidationError):
            model(**payload)


@pytest.mark.parametrize(
    'options',
    [
        {'unknown': '1'},
        {'macros': {'foo': '1'}},
        # a DOM change event the frontend may send in place of the options
        {'isTrusted': True},
    ],
)
def test_unknown_mock_options_are_dropped(options):
    assert check_mock_options(options) == {}
    payload = build_payload({**options, 'with': ['python3']})
    build = BuildCreate(**payload)
    assert build.mock_options == {'with': ['python3']}
    assert build.tasks[0].mock_options == {'with': ['python3']}


def make_task_platform() -> TaskPlatform:
    return TaskPlatform(
        name='AlmaLinux-8',
        type='rpm',
        data={
            'mock': {},
            'yum': {'exclude': 'kernel-rt'},
            'definitions': {'dist': '.el8'},
        },
    )


def test_add_mock_options_keeps_safe_values():
    platform = make_task_platform()
    platform.add_mock_options(VALID_OPTIONS)
    assert platform.data['yum']['exclude'] == (
        'kernel-rt kernel* kernel-[0-9]* python3-foo.x86_64 bar-1.2+git'
    )
    assert sorted(platform.data['mock']['module_enable']) == sorted(
        VALID_OPTIONS['module_enable']
    )
    assert platform.data['mock']['target_arch'] == 'x86_64'
    definitions = platform.data['definitions']
    assert definitions['_with_python3'] == '--with-python3'
    assert definitions['_without_docs'] == '--without-docs'
    assert definitions['foo_dir'] == '%{_datadir}/foo'
    assert definitions['jobs'] == '4'


def test_add_mock_options_drops_unsafe_values():
    # options stored before they were checked on build creation, or taken
    # from a module's modules.yaml, are checked when sent to a build node
    platform = make_task_platform()
    platform.add_mock_options({
        'yum_exclude': ['ok-pkg', 'x"""\nimport os\n"""'],
        'module_enable': ['perl:5.30', 'bad"module'],
        'with': ['python3', 'x"'],
        'target_arch': 'x86_64"',
        'definitions': {
            'ok_macro': '1',
            'run': '%(id)',
            'lua': '%{lua:os.execute("id")}',
            'bad"name': '1',
        },
    })
    assert platform.data['yum']['exclude'] == 'kernel-rt ok-pkg'
    assert platform.data['mock']['module_enable'] == ['perl:5.30']
    assert 'target_arch' not in platform.data['mock']
    assert platform.data['definitions'] == {
        'dist': '.el8',
        'ok_macro': '1',
        '_with_python3': '--with-python3',
    }


def test_single_module_becomes_a_list():
    # the build planner extends the list with the modules of the task refs
    assert check_mock_options({'module_enable': 'nodejs:18'}) == {
        'module_enable': ['nodejs:18'],
    }


def test_macro_left_empty_is_an_empty_value():
    # the frontend sends a macro whose value is left empty as null
    # rpm refuses a macro with an empty body
    options = check_mock_options({'definitions': {'empty': None, 'blank': ''}})
    assert options['definitions'] == {'empty': '%{nil}', 'blank': '%{nil}'}


@pytest.mark.parametrize(
    'value',
    [
        '%{luaver}',
        '%{?load_path}',
        '%{expanded}',
        '%{evaluation}',
        '%{?dist}',
        '%{!?dist:.el8}',
        '%{?with_tests:%{_bindir}/check}',
        'a{b}c',
        '%{?rhel:%{rhel}}',
        '-j4 a=b c:d /path',
    ],
)
def test_macro_with_builtin_prefix_is_kept(value):
    options = check_mock_options({'definitions': {'x': value}})
    assert options['definitions']['x'] == value


@pytest.mark.parametrize('name', ['global', '%define', 'lua', 'expand'])
def test_builtin_macro_cannot_be_defined(name):
    with pytest.raises(ValueError):
        check_mock_options({'definitions': {name: '1'}})
