"""Deployment-owned site configuration must fail closed without revealing secrets."""

import pytest
from pydantic import ValidationError

from pythoncontent.tenancy import Tenant, TenantRegistry


def sites():
    return TenantRegistry((
        Tenant(id='default', name='Biog', domains=('biog.example', 'www.biog.example'), database_env_prefix='BIOG'),
        Tenant(id='people', name='People', domains=('people.example',), database_env_prefix='PEOPLE', theme='modern'),
    ))


def environment():
    env = {'DATABASE_BACKEND': 'postgres', 'API_KEY': 'owner-secret-biog',
           'API_KEY_PEOPLE': 'owner-secret-people'}
    for prefix, database, user in [('BIOG', 'biog', 'biog_app'), ('PEOPLE', 'people', 'people_app')]:
        env.update({f'{prefix}_DB_HOST': 'cluster.example', f'{prefix}_DB_PORT': '25060',
                    f'{prefix}_DB_NAME': database, f'{prefix}_DB_USER': user,
                    f'{prefix}_DB_PASSWORD': 'private-password', f'{prefix}_DB_SSLMODE': 'require'})
    return env


def build(tenants=None, env=None):
    from pythoncontent.site_runtime import SiteRuntimeRegistry
    return SiteRuntimeRegistry.from_environment(sites() if tenants is None else tenants,
                                                environment() if env is None else env)


def test_site_fields_are_frozen_and_aliases_select_the_same_configuration():
    registry = sites()
    assert registry.resolve('WWW.BIOG.EXAMPLE.:443') is registry.resolve('biog.example')
    assert registry.resolve('biog.example').database_env_prefix == 'BIOG'
    assert registry.resolve('biog.example').theme == 'editorial'
    assert registry.resolve('people.example').theme == 'modern'
    with pytest.raises(ValidationError):
        registry.tenants[0].theme = 'modern'


@pytest.mark.parametrize('value', ['biog', 'BIOG-PROD', '', 'BIOG/PRIVATE', '../BIOG'])
def test_database_prefix_must_be_an_environment_prefix(value):
    with pytest.raises(ValidationError):
        Tenant(id='default', name='Biog', domains=('biog.example',), database_env_prefix=value)


@pytest.mark.parametrize('value', ['unknown', '../editorial', 'themes/editorial'])
def test_theme_is_an_allowlisted_identifier(value):
    with pytest.raises(ValidationError):
        Tenant(id='default', name='Biog', domains=('biog.example',), theme=value)


def test_biog_theme_is_selectable_without_changing_the_default():
    assert Tenant(id='default', name='Biog', domains=('biog.example',), theme='biog').theme == 'biog'
    assert Tenant(id='other', name='Other', domains=('other.example',)).theme == 'editorial'


@pytest.mark.parametrize('suffix', ['HOST', 'PORT', 'NAME', 'USER', 'PASSWORD'])
def test_complete_namespaced_credentials_are_required(suffix):
    env = environment()
    del env[f'PEOPLE_DB_{suffix}']
    with pytest.raises(ValueError) as error:
        build(env=env)
    assert 'private-password' not in str(error.value)
    assert 'owner-secret' not in str(error.value)


@pytest.mark.parametrize('port', ['0', '65536', 'private-password', '1.5'])
def test_namespaced_port_is_validated_without_leaking_values(port):
    env = environment()
    env['PEOPLE_DB_PORT'] = port
    with pytest.raises(ValueError) as error:
        build(env=env)
    assert 'private-password' not in str(error.value)


def test_url_and_component_forms_conflict():
    env = environment()
    env['PEOPLE_DATABASE_URL'] = 'postgresql://user:private-password@other.example/people'
    with pytest.raises(ValueError):
        build(env=env)


@pytest.mark.parametrize('url', ['sqlite:///private-password', 'invalid-private-password',
                                  'postgresql://cluster.example/people',
                                  'postgresql://user@cluster.example/people',
                                  'postgresql://user:private-password@cluster.example:0/people'])
def test_namespaced_url_requires_postgres_and_complete_credentials(url):
    env = environment()
    env = {key: value for key, value in env.items() if not key.startswith('PEOPLE_DB_')}
    env['PEOPLE_DATABASE_URL'] = url
    with pytest.raises(ValueError) as error:
        build(env=env)
    assert 'private-password' not in str(error.value)


@pytest.mark.parametrize('mutation', ['same_database', 'same_login', 'same_owner', 'missing_owner', 'blank_owner'])
def test_explicit_sites_require_distinct_database_login_and_owner_credentials(mutation):
    env = environment()
    if mutation == 'same_database':
        env['PEOPLE_DB_NAME'] = env['BIOG_DB_NAME']
        env['PEOPLE_DB_HOST'] = 'CLUSTER.EXAMPLE.'
    elif mutation == 'same_login':
        env['PEOPLE_DB_USER'] = env['BIOG_DB_USER']
    elif mutation == 'same_owner':
        env['API_KEY_PEOPLE'] = env['API_KEY']
    elif mutation == 'missing_owner':
        del env['API_KEY_PEOPLE']
    else:
        env['API_KEY_PEOPLE'] = ' \t'
    with pytest.raises(ValueError) as error:
        build(env=env)
    assert 'owner-secret' not in str(error.value)
    assert 'private-password' not in str(error.value)


def test_global_credentials_are_never_fallback_for_a_second_site():
    tenants = TenantRegistry(tuple(tenant.model_copy(update={'database_env_prefix': None}) for tenant in sites().tenants))
    env = {'DATABASE_BACKEND': 'postgres', 'PGSQL_DB': 'biog', 'PGSQL_USER': 'user',
           'PGSQL_PASSWORD': 'private-password', 'PGSQL_HOST': 'localhost', 'PGSQL_PORT': '5432'}
    with pytest.raises(ValueError):
        build(tenants, env)


def test_global_credentials_are_only_compatible_with_single_default_site():
    tenants = TenantRegistry((Tenant(id='people', name='People', domains=('people.example',)),))
    with pytest.raises(ValueError):
        build(tenants, {'DATABASE_BACKEND': 'postgres',
                        'DATABASE_URL': 'postgresql://user:private-password@localhost/biog'})


def test_owner_key_values_are_compared_after_authentication_normalization():
    env = environment()
    env['API_KEY_PEOPLE'] = '  ' + env['API_KEY'] + '  '
    with pytest.raises(ValueError):
        build(env=env)


@pytest.mark.parametrize('override', ['host=other.example', 'port=5433', 'user=shared',
                                     'password=private-password', 'dbname=biog', 'service=shared'])
def test_database_url_query_cannot_override_the_validated_database_identity(override):
    env = {key: value for key, value in environment().items() if not key.startswith('PEOPLE_DB_')}
    env['PEOPLE_DATABASE_URL'] = 'postgresql://people:private-password@cluster.example/people?' + override
    with pytest.raises(ValueError) as error:
        build(env=env)
    assert 'private-password' not in str(error.value)


def test_database_prefix_references_must_be_unique_even_in_mock_mode():
    with pytest.raises(ValueError):
        TenantRegistry((sites().tenants[0], sites().tenants[1].model_copy(update={'database_env_prefix': 'BIOG'})))


def test_accidental_inline_credentials_are_rejected_without_echoing_the_value():
    with pytest.raises(ValidationError) as error:
        Tenant.model_validate({'id': 'default', 'name': 'Biog', 'domains': ['biog.example'],
                               'database_url': 'private-password'})
    assert 'private-password' not in str(error.value)
