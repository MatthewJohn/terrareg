
import contextlib
import datetime
import hashlib
import hmac
from typing import Optional, Union
from enum import Enum
import os
import json
import re
import secrets
from tempfile import mkdtemp
import tempfile
import urllib.parse
import gnupg
from typing import List

import sqlalchemy
import semantic_version
import markdown
import pygraphviz
import networkx as nx

from terrareg.loose_version import LooseVersion
import terrareg.analytics
from terrareg.database import Database
import terrareg.config
import terrareg.audit
import terrareg.audit_action
from terrareg.namespace_type import NamespaceType
import terrareg.result_data
from terrareg.errors import (
    DuplicateGpgKeyError, DuplicateModuleProviderError, DuplicateNamespaceDisplayNameError, GitProviderInUseError, GitProviderManagedByConfigurationError, GpgKeyInUseError, InvalidGpgKeyError, InvalidModuleNameError, InvalidModuleProviderNameError, InvalidNamespaceDisplayNameError, InvalidUserGroupNameError,
    InvalidVersionError, ModuleProviderRedirectForceDeletionNotAllowedError, ModuleProviderRedirectInUseError, NamespaceAlreadyExistsError, NamespaceNotEmptyError, NoModuleVersionAvailableError,
    InvalidGitTagFormatError, InvalidNamespaceNameError, NonExistentModuleProviderRedirectError, NonExistentNamespaceRedirectError, ReindexingExistingModuleVersionsIsProhibitedError, RepositoryUrlContainsInvalidPortError, RepositoryUrlContainsInvalidTemplateError,
    RepositoryUrlDoesNotContainValidSchemeError,
    RepositoryUrlContainsInvalidSchemeError,
    RepositoryUrlDoesNotContainHostError,
    RepositoryUrlDoesNotContainPathError,
    InvalidApiKeyTypeError,
    InvalidGitProviderConfigError,
    ModuleProviderCustomGitRepositoryUrlNotAllowedError,
    NoModuleDownloadMethodConfiguredError,
    ProviderNameNotPermittedError, RepositoryUrlParseError
)
import terrareg.version_constraint
from terrareg.utils import convert_markdown_to_html, get_public_url_details, safe_join_paths, sanitise_html_content
from terrareg.validators import GitUrlValidator
from terrareg.constants import EXTRACTION_VERSION
from terrareg.presigned_url import TerraformSourcePresignedUrl
import terrareg.provider_model
import terrareg.provider_version_model
import terrareg.registry_resource_type
import terrareg.file_storage
import terrareg.provider_source.factory
import terrareg.provider_source.base


class Session:
    """Provide interface to get and set sessions"""

    SESSION_ID_LENGTH = 32

    @classmethod
    def create_session(cls):
        """Create new session object."""
        db = Database.get()
        with db.get_connection() as conn:
            session_id = secrets.token_urlsafe(cls.SESSION_ID_LENGTH)
            conn.execute(db.session.insert().values(
                id=session_id,
                expiry=(datetime.datetime.now() + datetime.timedelta(minutes=terrareg.config.Config().ADMIN_SESSION_EXPIRY_MINS))
            ))

            return cls(session_id=session_id)

    @classmethod
    def check_session(cls, session_id):
        """Get session object."""
        # Check session ID is not empty
        if not session_id:
            return None

        # Check if session exists in database and is still valid
        db = Database.get()
        with db.get_connection() as conn:
            res = conn.execute(sqlalchemy.select(db.session).where(
                db.session.c.id==session_id,
                db.session.c.expiry >= datetime.datetime.now()
            ))
            row = res.fetchone()
        # If no rows found in database, return None
        if not row:
            return None

        return cls(session_id=session_id)

    @classmethod
    def cleanup_old_sessions(cls):
        """Delete old sessions from database that have expired."""
        db = Database.get()
        with db.get_connection() as conn:
            conn.execute(db.session.delete().where(
                db.session.c.expiry < datetime.datetime.now()
            ))

    @property
    def id(self):
        """Return ID of session"""
        return self._session_id

    @property
    def provider_source_auth(self):
        """Return provider source authentication details"""
        db = Database.get()
        with db.get_connection() as conn:
            res = conn.execute(sqlalchemy.select(db.session).where(
                db.session.c.id==self._session_id,
                db.session.c.expiry >= datetime.datetime.now()
            ))
            row = res.fetchone()
        if not row:
            return None

        return json.loads(Database.decode_blob((row._mapping['provider_source_auth'] or b'{}')))

    @provider_source_auth.setter
    def provider_source_auth(self, new):
        """Update provider source authentication details in session"""
        db = Database.get()
        with db.get_connection() as conn:
            conn.execute(db.session.update().where(
                db.session.c.id==self._session_id
            ).values(
                provider_source_auth=Database.encode_blob(json.dumps(new))
            ))

    def __init__(self, session_id):
        """Store current session ID."""
        self._session_id = session_id

    def delete(self):
        """Delete session from database"""
        db = Database.get()
        with db.get_connection() as conn:
            conn.execute(db.session.delete().where(
                db.session.c.id==self.id
            ))


class UserGroup:

    @staticmethod
    def _validate_name(name):
        """Validate name of user group"""
        if not re.match(r'^[\s0-9a-zA-Z-_]+$', name):
            raise InvalidUserGroupNameError('User group name is invalid')
        return True

    @classmethod
    def get_by_group_name(cls, name):
        """Obtain group by name."""
        db = Database.get()
        with db.get_connection() as conn:
            res = conn.execute(sqlalchemy.select(db.user_group).where(
                db.user_group.c.name==name
            ))
            if row := res.fetchone():
                return cls(name=row._mapping['name'])

            return None

    @classmethod
    def create(cls, name, site_admin):
        """Create user group"""
        # Check if group exists with name
        if cls.get_by_group_name(name=name):
            return None

        # Check group name
        if not cls._validate_name(name):
            return None

        cls._insert_into_database(name=name, site_admin=site_admin)

        obj = cls(name=name)

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.USER_GROUP_CREATE,
            object_type=obj.__class__.__name__,
            object_id=obj.name,
            old_value=None, new_value=None
        )

        return obj

    @classmethod
    def _insert_into_database(cls, name, site_admin):
        """Insert new user group into database."""
        db = Database.get()
        with db.get_connection() as conn:
            conn.execute(db.user_group.insert().values(
                name=name, site_admin=site_admin
            ))

    @classmethod
    def get_all_user_groups(cls):
        """Obtain all user groups."""
        db = Database.get()
        with db.get_connection() as conn:
            res = conn.execute(sqlalchemy.select(db.user_group))
            return [
                cls(row._mapping['name'])
                for row in res.fetchall()
            ]

    @property
    def pk(self):
        """Return DB ID of user group"""
        return self._get_db_row()._mapping['id']

    @property
    def name(self):
        """Return name of user group"""
        return self._name

    @property
    def site_admin(self):
        """Return site_admin property of user group"""
        return self._get_db_row()._mapping['site_admin']

    def __init__(self, name):
        """Store member variables"""
        self._name = name
        self._row_cache = None

    def __eq__(self, __o):
        """Check if two user groups are the same"""
        if isinstance(__o, self.__class__):
            return self.pk == __o.pk and self.name == __o.name and self.site_admin == __o.site_admin
        return super(UserGroup, self).__eq__(__o)

    def _get_db_row(self):
        """Return DB row for user group."""
        if self._row_cache is None:
            db = Database.get()
            # Obtain row from user group table.
            select = sqlalchemy.select(db.user_group).where(
                db.user_group.c.name == self._name
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._row_cache = res.fetchone()
        return self._row_cache

    def delete(self):
        """Delete user group"""
        for group_permission in UserGroupNamespacePermission.get_permissions_by_user_group(self):
            group_permission.delete()

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.USER_GROUP_DELETE,
            object_type=self.__class__.__name__,
            object_id=self.name,
            old_value=None, new_value=None
        )

        self._delete_from_database()

    def _delete_from_database(self):
        """Delete row from database"""
        db = Database.get()
        with db.get_connection() as conn:
            conn.execute(db.user_group.delete().where(
                db.user_group.c.id==self.pk
            ))


class UserGroupNamespacePermission:

    @classmethod
    def get_permissions_by_user_group(cls, user_group):
        """Return permissions by user group"""
        db = Database.get()
        with db.get_connection() as conn:
            query = sqlalchemy.select(
                db.user_group.c.name.label('user_group_name'),
                db.namespace.c.namespace.label('namespace_name')
            ).select_from(
                db.user_group_namespace_permission
            ).join(
                db.user_group,
                db.user_group_namespace_permission.c.user_group_id==db.user_group.c.id
            ).join(
                db.namespace,
                db.user_group_namespace_permission.c.namespace_id==db.namespace.c.id
            ).where(
                db.user_group.c.id==user_group.pk
            )
            res = conn.execute(query)

            return [
                cls(
                    user_group=UserGroup(name=r._mapping['user_group_name']),
                    namespace=Namespace(name=r._mapping['namespace_name'])
                )
                for r in res.fetchall()
            ]

    @classmethod
    def get_permissions_by_namespace(cls, namespace):
        """Return permissions by namespace"""
        db = Database.get()
        with db.get_connection() as conn:
            query = sqlalchemy.select(
                db.user_group.c.name.label('user_group_name'),
                db.namespace.c.namespace.label('namespace_name')
            ).select_from(
                db.user_group_namespace_permission
            ).join(
                db.user_group,
                db.user_group_namespace_permission.c.user_group_id==db.user_group.c.id
            ).join(
                db.namespace,
                db.user_group_namespace_permission.c.namespace_id==db.namespace.c.id
            ).where(
                db.namespace.c.id==namespace.pk
            )
            res = conn.execute(query)

            return [
                cls(
                    user_group=UserGroup(name=r._mapping['user_group_name']),
                    namespace=Namespace(name=r._mapping['namespace_name'])
                )
                for r in res.fetchall()
            ]

    @classmethod
    def get_permissions_by_user_group_and_namespace(cls, user_group, namespace):
        """Return permission by user group and namespace"""
        permissions = cls.get_permissions_by_user_groups_and_namespace([user_group], namespace)
        if len(permissions) > 1:
            raise Exception('Found more than 1 permission for user group/namespace')
        return permissions[0] if permissions else None

    @classmethod
    def get_permissions_by_user_groups_and_namespace(cls, user_groups, namespace):
        """Obtain user permission by multiple user groups for a single namespace"""
        db = Database.get()
        user_group_ids = [user_group.pk for user_group in user_groups]
        user_group_mapping = {
            user_group.name: user_group
            for user_group in user_groups
        }
        with db.get_connection() as conn:
            query = sqlalchemy.select(
                db.user_group.c.name.label('user_group_name')
            ).join(
                db.user_group,
                db.user_group_namespace_permission.c.user_group_id==db.user_group.c.id
            ).where(
                db.user_group.c.id.in_(user_group_ids),
                db.user_group_namespace_permission.c.namespace_id==namespace.pk
            )
            res = conn.execute(query)
            permissions = [
                cls(user_group=user_group_mapping[row._mapping['user_group_name']], namespace=namespace)
                for row in res
            ]

            return permissions

    @classmethod
    def create(cls, user_group, namespace, permission_type):
        """Create user group namespace permission"""
        # Check if permission already exists
        if cls.get_permissions_by_user_group_and_namespace(
                user_group=user_group,
                namespace=namespace):
            return None

        cls._insert_into_database(
            user_group=user_group,
            namespace=namespace,
            permission_type=permission_type)

        obj = cls(user_group=user_group, namespace=namespace)

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.USER_GROUP_NAMESPACE_PERMISSION_ADD,
            object_type=obj.__class__.__name__,
            object_id=obj.id,
            old_value=None, new_value=None
        )

        return obj

    @classmethod
    def _insert_into_database(cls, user_group, namespace, permission_type):
        """Insert permission into database"""
        db = Database.get()
        with db.get_connection() as conn:
            conn.execute(db.user_group_namespace_permission.insert().values(
                user_group_id=user_group.pk,
                namespace_id=namespace.pk,
                permission_type=permission_type
            ))

    @property
    def id(self):
        """Return identifiable name of object"""
        return '{user_group}/{namespace}'.format(
            user_group=self.user_group.name,
            namespace=self.namespace.name
        )

    @property
    def user_group(self):
        """Return user group."""
        return self._user_group

    @property
    def namespace(self):
        """Return namespace."""
        return self._namespace

    @property
    def permission_type(self):
        """Return permission."""
        return self._get_db_row()._mapping['permission_type']

    def __init__(self, user_group, namespace):
        """Store member variables."""
        self._user_group = user_group
        self._namespace = namespace
        self._row_cache = None

    def __eq__(self, __o):
        """Check if two user group namespace permissions are the same"""
        if isinstance(__o, self.__class__):
            return (
                self.namespace.pk == __o.namespace.pk and
                self.user_group.pk == __o.user_group.pk and
                self.permission_type == __o.permission_type
            )
        return super(UserGroupNamespacePermission, self).__eq__(__o)

    def _get_db_row(self):
        """Return DB row for user group."""
        if self._row_cache is None:
            db = Database.get()
            # Obtain row from user group table.
            select = sqlalchemy.select(
                db.user_group_namespace_permission
            ).where(
                db.user_group_namespace_permission.c.user_group_id==self._user_group.pk,
                db.user_group_namespace_permission.c.namespace_id==self._namespace.pk
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._row_cache = res.fetchone()
        return self._row_cache

    def delete(self, create_audit_event=True):
        """Delete user group namespace permission."""
        if create_audit_event:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.USER_GROUP_NAMESPACE_PERMISSION_DELETE,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=None, new_value=None
            )

        self._delete_from_database()

    def _delete_from_database(self):
        """Delete row from database"""
        db = Database.get()
        with db.get_connection() as conn:
            conn.execute(db.user_group_namespace_permission.delete().where(
                db.user_group_namespace_permission.c.user_group_id==self.user_group.pk,
                db.user_group_namespace_permission.c.namespace_id==self.namespace.pk
            ))


class ApiKeyType(Enum):
    """Supported API key types."""

    ADMIN = 'admin'
    UPLOAD = 'upload'
    PUBLISH = 'publish'
    UPLOAD_AND_PUBLISH = 'upload_and_publish'


class ApiKey:
    """Interface to create and validate UI-managed API keys."""

    TOKEN_BYTES = 32
    PREFIX_LENGTH = 8
    PBKDF2_ITERATIONS = 600000

    @classmethod
    def _normalise_key_type(cls, key_type):
        """Convert key type to a validated string value."""
        if isinstance(key_type, ApiKeyType):
            return key_type.value

        if isinstance(key_type, str):
            key_type = key_type.lower()
            if key_type == 'module_full':
                key_type = ApiKeyType.UPLOAD_AND_PUBLISH.value
            valid_key_types = [api_key_type.value for api_key_type in ApiKeyType]
            if key_type in valid_key_types:
                return key_type

        raise InvalidApiKeyTypeError('Invalid API key type: {}'.format(key_type))

    @classmethod
    def _generate_key_hash(cls, api_key, salt):
        """Generate a stable PBKDF2 hash for an API key."""
        return hashlib.pbkdf2_hmac(
            'sha256',
            api_key.encode('utf-8'),
            salt.encode('utf-8'),
            cls.PBKDF2_ITERATIONS
        ).hex()

    @classmethod
    def create(cls, name, key_type, created_by=None, expires_at=None, namespace=None):
        """Create an API key and return the model plus the plaintext secret."""
        key_type = cls._normalise_key_type(key_type)
        plaintext_key = secrets.token_urlsafe(cls.TOKEN_BYTES)
        salt = secrets.token_hex(16)
        key_hash = cls._generate_key_hash(plaintext_key, salt)

        db = Database.get()
        insert = db.api_key.insert().values(
            name=name,
            key_type=key_type,
            key_prefix=plaintext_key[:cls.PREFIX_LENGTH],
            key_hash=key_hash,
            key_salt=salt,
            created_at=datetime.datetime.now(),
            created_by=created_by,
            last_used_at=None,
            expires_at=expires_at,
            is_active=True,
            namespace=namespace or None,
        )

        with db.get_connection() as conn:
            res = conn.execute(insert)

        return cls(id=res.inserted_primary_key[0]), plaintext_key

    @classmethod
    def get(cls, id):
        """Get API key by primary key."""
        api_key = cls(id=id)
        if api_key._get_db_row() is None:
            return None
        return api_key

    @classmethod
    def get_all(cls, key_type=None):
        """Return all API keys, optionally filtered by type."""
        db = Database.get()
        select = db.api_key.select()
        if key_type is not None:
            select = select.where(db.api_key.c.key_type == cls._normalise_key_type(key_type))

        with db.get_connection() as conn:
            return [
                cls(id=row['id'])
                for row in conn.execute(select)
            ]

    @classmethod
    def has_active_keys(cls, key_type):
        """Whether any active, non-expired API keys exist for the type."""
        db = Database.get()
        select = sqlalchemy.select(db.api_key.c.id).where(
            db.api_key.c.key_type == cls._normalise_key_type(key_type),
            db.api_key.c.is_active == True,
            sqlalchemy.or_(
                db.api_key.c.expires_at.is_(None),
                db.api_key.c.expires_at > datetime.datetime.now()
            )
        ).limit(1)

        with db.get_connection() as conn:
            return conn.execute(select).fetchone() is not None

    @classmethod
    def verify_key(cls, api_key, key_type):
        """Validate a plaintext API key against stored hashes."""
        key_type = cls._normalise_key_type(key_type)
        db = Database.get()
        select = db.api_key.select().where(
            db.api_key.c.key_type == key_type,
            db.api_key.c.is_active == True,
            sqlalchemy.or_(
                db.api_key.c.expires_at.is_(None),
                db.api_key.c.expires_at > datetime.datetime.now()
            )
        )

        with db.get_connection() as conn:
            for row in conn.execute(select):
                candidate_hash = cls._generate_key_hash(api_key, row['key_salt'])
                if hmac.compare_digest(candidate_hash, row['key_hash']):
                    return cls(id=row['id'])
        return None

    @property
    def pk(self):
        """Return DB ID for API key."""
        return self._get_db_row()['id']

    @property
    def name(self):
        """Return API key name."""
        return self._get_db_row()['name']

    @property
    def key_type(self):
        """Return API key type."""
        return self._get_db_row()['key_type']

    @property
    def key_prefix(self):
        """Return API key prefix."""
        return self._get_db_row()['key_prefix']

    @property
    def created_at(self):
        """Return API key creation timestamp."""
        return self._get_db_row()['created_at']

    @property
    def created_by(self):
        """Return API key creator."""
        return self._get_db_row()['created_by']

    @property
    def last_used_at(self):
        """Return API key last usage timestamp."""
        return self._get_db_row()['last_used_at']

    @property
    def expires_at(self):
        """Return API key expiry timestamp."""
        return self._get_db_row()['expires_at']

    @property
    def is_active(self):
        """Return whether API key is active."""
        return self._get_db_row()['is_active']

    @property
    def namespace(self):
        """Return optional namespace restriction for this API key."""
        return self._get_db_row()['namespace']

    def __init__(self, id):
        """Store member variable for ID."""
        self._id = id
        self._row_cache = None

    def mark_used(self):
        """Update last-used time for the API key."""
        db = Database.get()
        update = db.api_key.update().where(
            db.api_key.c.id == self.pk
        ).values(last_used_at=datetime.datetime.now())
        with db.get_connection() as conn:
            conn.execute(update)
        self._row_cache = None

    def revoke(self):
        """Deactivate the API key."""
        db = Database.get()
        update = db.api_key.update().where(
            db.api_key.c.id == self.pk
        ).values(is_active=False)
        with db.get_connection() as conn:
            conn.execute(update)
        self._row_cache = None

    def delete(self):
        """Delete the API key."""
        db = Database.get()
        delete = db.api_key.delete().where(db.api_key.c.id == self.pk)
        with db.get_connection() as conn:
            conn.execute(delete)
        self._row_cache = None

    def _get_db_row(self):
        """Return DB row for API key."""
        if self._row_cache is None:
            db = Database.get()
            select = db.api_key.select().where(db.api_key.c.id == self._id)
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._row_cache = res.fetchone()
        return self._row_cache


class GitProvider:
    """Interface to specify how modules should interact with known git providers."""

    _PROVIDER_TEMPLATE_VALIDATIONS = (
        ('base_url_template', {
            'requires_namespace_placeholder': True,
            'requires_module_placeholder': True,
            'requires_tag_placeholder': False,
            'requires_path_placeholder': False,
        }),
        ('clone_url_template', {
            'requires_namespace_placeholder': True,
            'requires_module_placeholder': True,
            'requires_tag_placeholder': False,
            'requires_path_placeholder': False,
        }),
        ('browse_url_template', {
            'requires_namespace_placeholder': True,
            'requires_module_placeholder': True,
            'requires_tag_placeholder': True,
            'requires_path_placeholder': True,
        }),
    )

    @classmethod
    def _normalise_git_path_template(cls, git_path_template):
        """Convert empty git path values to None."""
        return git_path_template or None

    @classmethod
    def _raise_template_validation_error(cls, field_name, exc):
        """Raise the original validation error type with field context."""
        raise exc.__class__(f'{field_name}: {exc}') from exc

    @classmethod
    def _validate_provider_config(
        cls, name, base_url_template, clone_url_template,
        browse_url_template, git_path_template=None
    ):
        """Validate git provider configuration."""
        required_attributes = {
            'name': name,
            'base_url': base_url_template,
            'clone_url': clone_url_template,
            'browse_url': browse_url_template,
        }
        for attribute, value in required_attributes.items():
            if not isinstance(value, str) or not value.strip():
                raise InvalidGitProviderConfigError(
                    'Git provider config does not contain required attribute: {}'.format(attribute))

        git_path_template = cls._normalise_git_path_template(git_path_template)

        if git_path_template:
            try:
                GitUrlValidator(git_path_template).validate()
            except RepositoryUrlParseError as exc:
                cls._raise_template_validation_error('git_path_template', exc)

        validation_suffix = git_path_template or ''

        provider_templates = {
            'base_url_template': base_url_template,
            'clone_url_template': clone_url_template,
            'browse_url_template': browse_url_template,
        }
        for field_name, validation_kwargs in cls._PROVIDER_TEMPLATE_VALIDATIONS:
            try:
                GitUrlValidator(provider_templates[field_name] + validation_suffix).validate(
                    **validation_kwargs
                )
            except RepositoryUrlParseError as exc:
                cls._raise_template_validation_error(field_name, exc)

        return git_path_template

    @classmethod
    def _get_config_managed_provider_names(cls):
        """Return provider names managed by startup configuration."""
        configured_providers = json.loads(terrareg.config.Config().GIT_PROVIDER_CONFIG)
        return {
            provider['name']
            for provider in configured_providers
            if isinstance(provider, dict) and provider.get('name')
        }

    @classmethod
    def _ensure_name_not_managed_by_config(cls, name):
        """Ensure provider name is not controlled by startup configuration."""
        if name in cls._get_config_managed_provider_names():
            raise GitProviderManagedByConfigurationError(
                'Git provider {} is managed by GIT_PROVIDER_CONFIG and cannot be modified via the web interface'.format(name)
            )

    @staticmethod
    def initialise_from_config():
        """Load git providers from config into database."""
        git_provider_config = json.loads(terrareg.config.Config().GIT_PROVIDER_CONFIG)
        db = Database.get()
        for git_provider_config in git_provider_config:
            git_path_template = GitProvider._validate_provider_config(
                name=git_provider_config.get('name'),
                base_url_template=git_provider_config.get('base_url'),
                clone_url_template=git_provider_config.get('clone_url'),
                browse_url_template=git_provider_config.get('browse_url'),
                git_path_template=git_provider_config.get('git_path', '')
            )

            # Check if git provider exists in DB
            existing_git_provider = GitProvider.get_by_name(name=git_provider_config['name'])
            if existing_git_provider:
                # Update existing row
                upsert = db.git_provider.update().where(
                    db.git_provider.c.id == existing_git_provider.pk
                ).values(
                    base_url_template=git_provider_config['base_url'],
                    clone_url_template=git_provider_config['clone_url'],
                    browse_url_template=git_provider_config['browse_url'],
                    git_path_template=git_path_template,
                )
            else:
                upsert = db.git_provider.insert().values(
                    name=git_provider_config['name'],
                    base_url_template=git_provider_config['base_url'],
                    clone_url_template=git_provider_config['clone_url'],
                    browse_url_template=git_provider_config['browse_url'],
                    git_path_template=git_path_template,
                )
            with db.get_connection() as conn:
                conn.execute(upsert)

    @classmethod
    def create(cls, name, base_url_template, clone_url_template, browse_url_template, git_path_template=None):
        """Create a git provider."""
        cls._ensure_name_not_managed_by_config(name)
        if cls.get_by_name(name=name):
            raise InvalidGitProviderConfigError(
                'Git provider with name {} already exists'.format(name)
            )

        git_path_template = cls._validate_provider_config(
            name=name,
            base_url_template=base_url_template,
            clone_url_template=clone_url_template,
            browse_url_template=browse_url_template,
            git_path_template=git_path_template,
        )

        db = Database.get()
        insert = db.git_provider.insert().values(
            name=name,
            base_url_template=base_url_template,
            clone_url_template=clone_url_template,
            browse_url_template=browse_url_template,
            git_path_template=git_path_template,
        )
        with db.get_connection() as conn:
            res = conn.execute(insert)

        return cls(id=res.inserted_primary_key[0])

    @classmethod
    def get_by_name(cls, name):
        """Return instance of git provider by name."""
        db = Database.get()
        # Obtain row from git providers table where name
        # matches git provider name
        select = sqlalchemy.select(db.git_provider).where(
            db.git_provider.c.name == name
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            row = res.fetchone()

        # If git provider found with name, return instance
        # of git provider object with ID
        if row:
            return cls(id=row._mapping['id'])

        # Otherwise return None
        return None

    @classmethod
    def get_all(cls):
        """Return all repository providers."""
        db = Database.get()
        # Obtain row from git providers table where name
        # matches git provider name
        select = sqlalchemy.select(db.git_provider)
        with db.get_connection() as conn:
            res = conn.execute(select)
            return [
                cls(id=row._mapping['id'])
                for row in res
            ]

    @classmethod
    def get(cls, id):
        """Create object and validate that it exists."""
        git_provider = cls(id=id)
        if git_provider._get_db_row() is None:
            return None
        return git_provider

    @property
    def pk(self):
        """Return DB ID for git provider."""
        return self._get_db_row()._mapping['id']

    @property
    def name(self):
        """Return name for git provider."""
        return self._get_db_row()._mapping['name']

    @property
    def clone_url_template(self):
        """Return clone_url_template for git provider."""
        return self._get_db_row()._mapping['clone_url_template']

    @property
    def base_url_template(self):
        """Return base_url for git provider."""
        return self._get_db_row()._mapping['base_url_template']

    @property
    def browse_url_template(self):
        """Return browse_url for git provider."""
        return self._get_db_row()._mapping['browse_url_template']

    @property
    def git_path_template(self):
        """Return git_path for git provider."""
        return self._get_db_row()._mapping['git_path_template']

    def __eq__(self, __o):
        """Check if two git providers are the same"""
        if isinstance(__o, self.__class__):
            return self.pk == __o.pk
        return super(GitProvider, self).__eq__(__o)

    def __init__(self, id):
        """Store member variable for ID."""
        self._id = id
        self._row_cache = None

    def update(self, name, base_url_template, clone_url_template, browse_url_template, git_path_template=None):
        """Update git provider attributes."""
        self._ensure_name_not_managed_by_config(self.name)
        if name != self.name:
            self._ensure_name_not_managed_by_config(name)
            existing_provider = self.get_by_name(name=name)
            if existing_provider and existing_provider.pk != self.pk:
                raise InvalidGitProviderConfigError(
                    'Git provider with name {} already exists'.format(name)
                )

        git_path_template = self._validate_provider_config(
            name=name,
            base_url_template=base_url_template,
            clone_url_template=clone_url_template,
            browse_url_template=browse_url_template,
            git_path_template=git_path_template,
        )

        db = Database.get()
        update = db.git_provider.update().where(
            db.git_provider.c.id == self.pk
        ).values(
            name=name,
            base_url_template=base_url_template,
            clone_url_template=clone_url_template,
            browse_url_template=browse_url_template,
            git_path_template=git_path_template,
        )
        with db.get_connection() as conn:
            conn.execute(update)

        self._row_cache = None

    def get_usage_count(self):
        """Return number of module providers using this git provider."""
        db = Database.get()
        select = sqlalchemy.select(
            sqlalchemy.func.count('*').label('count')
        ).select_from(
            db.module_provider
        ).where(
            db.module_provider.c.git_provider_id == self.pk
        )
        with db.get_connection() as conn:
            return conn.execute(select).fetchone()['count']

    def delete(self):
        """Delete git provider if it is not in use."""
        self._ensure_name_not_managed_by_config(self.name)
        usage_count = self.get_usage_count()
        if usage_count:
            raise GitProviderInUseError(
                'Cannot delete git provider {} as it is in use by {} module providers'.format(
                    self.name, usage_count
                )
            )

        db = Database.get()
        delete = db.git_provider.delete().where(
            db.git_provider.c.id == self.pk
        )
        with db.get_connection() as conn:
            conn.execute(delete)

        self._row_cache = None

    def _get_db_row(self):
        """Return DB row for git provider."""
        if self._row_cache is None:
            db = Database.get()
            # Obtain row from git providers table for git provider.
            select = sqlalchemy.select(db.git_provider).where(
                db.git_provider.c.id == self._id
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._row_cache = res.fetchone()
        return self._row_cache


class NamespaceRedirect(object):
    """Redirect objects for providing redirects after a namespace name has changed"""

    @classmethod
    def create(cls, namespace, name):
        """Create instance of object in database."""
        # Create module provider
        db = Database.get()
        namespace_redirect_insert = db.namespace_redirect.insert().values(
            namespace_id=namespace.pk,
            name=name
        )
        with db.get_connection() as conn:
            conn.execute(namespace_redirect_insert)

    @classmethod
    def delete_by_namespace(cls, namespace):
        """Delete all redirects for a given namespace"""
        db = Database.get()
        delete = sqlalchemy.delete(db.namespace_redirect).where(
            db.namespace_redirect.c.namespace_id==namespace.pk
        )
        with db.get_connection() as conn:
            conn.execute(delete)

    @classmethod
    def get_by_namespace(cls, namespace):
        """Return list of Namespace redirect objects that have the given namespace as destination"""
        db = Database.get()
        select = sqlalchemy.select(
            db.namespace_redirect.c.id
        ).select_from(
            db.namespace_redirect
        ).where(
            db.namespace_redirect.c.namespace_id==namespace.pk
        )

        with db.get_connection() as conn:
            rows = conn.execute(select).all()

        return [
            cls(pk=row._mapping['id'])
            for row in rows
        ]

    @classmethod
    def get_namespace_by_name(cls, name, case_insensitive=False):
        """Get namespace redirect by name"""
        db = Database.get()
        # Get namespace table namespace column,
        # joined from namespace redirect table,
        # using
        select = sqlalchemy.select(
            db.namespace.c.namespace
        ).select_from(
            db.namespace_redirect
        ).join(
            db.namespace,
            db.namespace_redirect.c.namespace_id==db.namespace.c.id
        )

        if case_insensitive:
            select = select.where(
                db.namespace_redirect.c.name == name
            )
        else:
            select = select.where(
                db.namespace_redirect.c.name.like(name)
            )

        with db.get_connection() as conn:
            res = conn.execute(select)
            row = res.fetchone()
        if not row:
            return None

        return Namespace.get(name=row._mapping['namespace'])

    @property
    def name(self):
        """Return source name for redirect"""
        return self._get_db_row()._mapping['name']

    @property
    def namespace_id(self):
        """Return source namespace ID for redirect"""
        return self._get_db_row()._mapping['namespace_id']

    def __init__(self, pk):
        """Store member variable"""
        self._pk = pk
        self._cache_db_row = self._get_db_row()

    def _get_db_row(self):
        """Return database row for module provider."""
        db = Database.get()
        select = sqlalchemy.select(db.namespace_redirect).where(
            db.namespace_redirect.c.id == self._pk
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            data = res.fetchone()
            if not data:
                raise NonExistentNamespaceRedirectError("Namespace redirect does not exist with the given ID")
            return data


class Namespace(object):

    @classmethod
    def get(cls, name, create=False, include_redirect=True, case_insensitive=False):
        """Create object and ensure the object exists."""
        obj = cls(name=name)

        # If there is no row, the module provider does not exist
        if obj._get_db_row() is None:

            # Check for redirect
            if include_redirect and (redirect_namespace := NamespaceRedirect.get_namespace_by_name(name=name, case_insensitive=case_insensitive)):
                return redirect_namespace

            # If set to create and auto module-provider creation
            # is enabled in config, create the module provider
            if create and terrareg.config.Config().AUTO_CREATE_NAMESPACE:
                cls.create(name=name, display_name=None)

                return obj

            # If not creating, return None
            return None

        # Otherwise, return object
        return obj

    @classmethod
    def get_by_display_name(cls, display_name):
        """Create object and ensure the object exists."""
        if not display_name:
            return None

        db = Database.get()
        display_name_query = sqlalchemy.select(
            db.namespace.c.namespace
        ).select_from(
            db.namespace
        ).where(
            # Use a like to use case-insensitive
            # match for pre-existing namespaces
            db.namespace.c.display_name.like(display_name)
        )
        with db.get_connection() as conn:
            res = conn.execute(display_name_query).fetchone()
            if res:
                return cls.get(res.namespace)

        return None

    @classmethod
    def get_by_pk(cls, pk):
        """Get namespace by pk"""
        if not pk:
            return None

        db = Database.get()
        display_name_query = sqlalchemy.select(
            db.namespace.c.namespace
        ).select_from(
            db.namespace
        ).where(
            # Use a like to use case-insensitive
            # match for pre-existing namespaces
            db.namespace.c.id==pk
        )
        with db.get_connection() as conn:
            res = conn.execute(display_name_query).fetchone()
            if res:
                return cls.get(res.namespace)

        return None

    @classmethod
    def get_by_case_insensitive_name(cls, name, include_redirect=True):
        """Get namespace by case-insensitive name match."""
        db = Database.get()

        select = sqlalchemy.select(
            db.namespace
        ).select_from(
            db.namespace
        ).where(
            # Use a like to use case-insensitive
            # match for pre-existing namespaces
            db.namespace.c.namespace.like(name)
        )
        with db.get_connection() as conn:
            res = conn.execute(select).fetchone()

            if res:
                return cls.get(res.namespace)

        # Check for redirect
        if include_redirect and (redirect_namespace := NamespaceRedirect.get_namespace_by_name(
                name=name, case_insensitive=True)):
            return redirect_namespace

        return None

    @classmethod
    def insert_into_database(cls, name, display_name, type_):
        """Insert new namespace into database"""
        db = Database.get()
        module_provider_insert = db.namespace.insert().values(
            namespace=name,
            display_name=display_name if display_name else None,
            namespace_type=type_
        )
        with db.get_connection() as conn:
            conn.execute(module_provider_insert)

    @classmethod
    def create(cls, name, display_name=None, type_=None):
        """Create instance of object in database."""
        # Validate name
        cls._validate_name(name)
        cls._validate_display_name(display_name)

        if type_ is None:
            type_ = NamespaceType.NONE

        if cls.get_by_case_insensitive_name(name, include_redirect=False):
            raise NamespaceAlreadyExistsError("A namespace already exists with this name")

        if cls.get_by_display_name(display_name):
            raise DuplicateNamespaceDisplayNameError("A namespace already has this display name")

        # Create namespace
        cls.insert_into_database(name=name, display_name=display_name, type_=type_)

        obj = cls(name=name)

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.NAMESPACE_CREATE,
            object_type=obj.__class__.__name__,
            object_id=obj.name,
            old_value=None, new_value=None
        )
        return obj

    @staticmethod
    def get_total_count():
        """Get total number of namespaces."""
        db = Database.get()
        counts = sqlalchemy.select(
            db.namespace.c.namespace
        ).select_from(
            db.namespace
        ).subquery()

        select = sqlalchemy.select(sqlalchemy.func.count()).select_from(counts)

        with db.get_connection() as conn:
            res = conn.execute(select)

            return res.scalar()

    @staticmethod
    def get_all(only_published=False, limit=None, offset=0,
                resource_type: 'terrareg.registry_resource_type.RegistryResourceType'=None) -> List['terrareg.result_data.ResultData']:
        """Return all namespaces."""
        db = Database.get()

        if only_published and resource_type is terrareg.registry_resource_type.RegistryResourceType.MODULE:
            # If only getting namespaces, with published/visible versions,
            # query module provider, joining to latest module version
            modules_query = db.select_module_provider_joined_latest_module_version(
                db.module_provider
            )

            modules_query = modules_query.where(
                db.module_version.c.published == True,
                db.module_version.c.beta == False
            )

            modules_query = modules_query.subquery()

            namespace_query = sqlalchemy.select(
                db.namespace.c.namespace
            ).select_from(
                modules_query
            ).join(
                db.namespace,
                db.namespace.c.id==modules_query.c.namespace_id
            ).group_by(
                db.namespace.c.namespace
            ).order_by(
                db.namespace.c.namespace
            )
        elif only_published and resource_type is terrareg.registry_resource_type.RegistryResourceType.PROVIDER:
            providers_query = db.select_provider_joined_latest_provider_version(
                db.provider
            ).subquery()

            namespace_query = sqlalchemy.select(
                db.namespace.c.namespace
            ).select_from(
                providers_query
            ).join(
                db.namespace,
                db.namespace.c.id==providers_query.c.namespace_id
            ).group_by(
                db.namespace.c.namespace
            ).order_by(
                db.namespace.c.namespace
            )
        else:
            namespace_query = sqlalchemy.select(
                db.namespace.c.namespace
            ).select_from(
                db.namespace
            ).group_by(
                db.namespace.c.namespace
            ).order_by(
                db.namespace.c.namespace
            )

        count_query = sqlalchemy.select(sqlalchemy.func.count()).select_from(namespace_query.subquery())

        limit_query = namespace_query
        if limit is not None:
            limit_query = namespace_query.limit(limit).offset(offset)

        with db.get_connection() as conn:
            count_res = conn.execute(count_query)

            res = conn.execute(limit_query)

            return terrareg.result_data.ResultData(
                offset=offset,
                limit=limit,
                rows=[
                    Namespace(name=r._mapping['namespace'])
                    for r in res
                ],
                count=count_res.scalar()
            )

    @property
    def base_directory(self):
        """Return base directory."""
        return safe_join_paths('/modules', self._name)

    @property
    def base_provider_directory(self):
        """Return base directory for providers"""
        return safe_join_paths('/providers', self._name)

    @property
    def name(self):
        """Return name."""
        return self._name

    @property
    def is_auto_verified(self):
        """Whether the namespace is set to verified in the config."""
        return self.name in terrareg.config.Config().VERIFIED_MODULE_NAMESPACES

    @property
    def trusted(self):
        """Whether namespace is trusted."""
        return self.name in terrareg.config.Config().TRUSTED_NAMESPACES

    @property
    def namespace_type(self):
        """Return type of namespace"""
        return self._get_db_row()._mapping['namespace_type']

    @property
    def default_provider_source(self) -> Optional['terrareg.provider_source.base.BaseProviderSource']:
        """Return the default provider source for this namespace."""
        try:
            row = self._get_db_row()
            provider_source_name = row._mapping['default_provider_source_name']
            if provider_source_name:
                return terrareg.provider_source.factory.ProviderSourceFactory.get().get_provider_source_by_name(
                    provider_source_name
                )
        except (KeyError, TypeError):
            # Column doesn't exist yet (migration not applied) or row is None
            pass
        return None

    @property
    def can_publish_providers(self):
        """Determine whether the namespace can publish providers"""
        # Ensure at least one GPG key is assigned with the namespace
        if not GpgKey.get_by_namespace(self):
            return False

        # Ensure the namespace is a github namespace
        if self.namespace_type not in [NamespaceType.GITHUB_USER, NamespaceType.GITHUB_ORGANISATION]:
            return False

        return True

    @staticmethod
    def _validate_name(name):
        """Validate name of namespace"""
        if (name is None or
                not re.match(r'^[0-9a-zA-Z][0-9a-zA-Z-_]*[0-9A-Za-z]$', name) or
                '__' in name):
            raise InvalidNamespaceNameError(
                'Namespace name is invalid - '
                'it can only contain alpha-numeric characters, '
                'hyphens and underscores, and must start/end with '
                'an alphanumeric character. '
                'Sequential underscores are not allowed.'
            )

    @staticmethod
    def _validate_display_name(display_name):
        """Determine if display name is valid"""
        if not display_name:
            return

        if not re.match(r'^[A-Za-z0-9][0-9A-Za-z\s\-_]*[A-Za-z0-9]$', display_name):
            raise InvalidNamespaceDisplayNameError('Namespace display name is invalid')

    @property
    def pk(self):
        """Return database ID of namespace."""
        db_row = self._get_db_row()
        if not db_row:
            return None
        return db_row._mapping['id']

    @property
    def display_name(self):
        """Return display name for namespace"""
        return self._get_db_row()._mapping["display_name"]

    def __eq__(self, __o):
        """Check if two namespaces are the same"""
        if isinstance(__o, self.__class__):
            return self.pk == __o.pk
        return super(Namespace, self).__eq__(__o)

    def __hash__(self):
        """Return hashed method of pk"""
        return hash(self.pk)

    def __init__(self, name: str):
        """Validate name and store member variables"""
        self._name = name
        self._cache_db_row = None

    def _get_db_row(self):
        """Return database row for namespace."""
        if self._cache_db_row is None:
            db = Database.get()
            select = sqlalchemy.select(db.namespace).where(
                db.namespace.c.namespace == self._name
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._cache_db_row = res.fetchone()

        return self._cache_db_row

    def update_display_name(self, new_display_name):
        """Update display name"""
        # If no change to display name, return early.
        # Handle comparison of empty string vs null
        if new_display_name == self.display_name or (not new_display_name and not self.display_name):
            return

        # Validate name
        self._validate_display_name(new_display_name)

        if duplicate_namespace := self.get_by_display_name(new_display_name):
            if duplicate_namespace.pk != self.pk:
                raise DuplicateNamespaceDisplayNameError("A namespace already has this display name")

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.NAMESPACE_MODIFY_DISPLAY_NAME,
            object_type=self.__class__.__name__,
            object_id=self.name,
            old_value=self.display_name,
            new_value=new_display_name
        )

        self.update_attributes(display_name=new_display_name)

    def update_name(self, new_name):
        """Update name"""
        # If no change to name, return early
        if new_name == self.name:
            return

        # Validate name
        self._validate_name(new_name)

        if duplicate_namespace := self.get_by_case_insensitive_name(new_name, include_redirect=False):
            if duplicate_namespace.pk != self.pk:
                raise NamespaceAlreadyExistsError("A namespace already exists with this name")

        # Create namespace redirect for old name
        NamespaceRedirect.create(namespace=self, name=self.name)

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.NAMESPACE_MODIFY_NAME,
            object_type=self.__class__.__name__,
            object_id=self.name,
            old_value=self.name,
            new_value=new_name
        )

        self.update_attributes(namespace=new_name)

        # Update member variable for name to new name
        self._name = new_name

    def update_default_provider_source(self, provider_source_name):
        """Update the default provider source for this namespace.

        Args:
            provider_source_name: Name of provider source to set as default,
                               empty string to unset, None to leave unchanged
        """
        # If None, no change requested
        if provider_source_name is None:
            return

        # If empty string, unset (set to None in DB)
        if provider_source_name == "":
            new_value = None
        else:
            # Validate provider source exists
            provider_source = terrareg.provider_source.factory.ProviderSourceFactory.get().get_provider_source_by_name(
                provider_source_name
            )
            if provider_source is None:
                raise terrareg.errors.InvalidProviderSourceNameError(
                    f"Provider source '{provider_source_name}' does not exist"
                )
            new_value = provider_source_name

        # Get old value
        try:
            old_value = self._get_db_row()._mapping['default_provider_source_name']
        except (KeyError, TypeError):
            old_value = None

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.NAMESPACE_MODIFY_DEFAULT_PROVIDER_SOURCE,
            object_type=self.__class__.__name__,
            object_id=self.name,
            old_value=old_value,
            new_value=new_value
        )

        self.update_attributes(default_provider_source_name=new_value)

    def update_attributes(self, **kwargs):
        """Update DB row."""
        db = Database.get()
        update = db.namespace.update(
        ).where(
            db.namespace.c.id==self.pk
        ).values(**kwargs)
        with db.get_connection() as conn:
            conn.execute(update)

        # Remove cached DB row
        self._cache_db_row = None

    def get_view_url(self, resource_type: 'terrareg.registry_resource_type.RegistryResourceType'):
        """Return view URL"""
        if resource_type is terrareg.registry_resource_type.RegistryResourceType.MODULE:
            url_part = "modules"
        elif resource_type is terrareg.registry_resource_type.RegistryResourceType.PROVIDER:
            url_part = "providers"
        return f"/{url_part}/{self.name}"

    def get_details(self):
        """Return custom terrareg details about namespace."""
        return {
            'is_auto_verified': self.is_auto_verified,
            'trusted': self.trusted,
            'display_name': self.display_name,
            'default_provider_source': self.default_provider_source.name if self.default_provider_source else None
        }

    def get_all_providers(self) -> List['terrareg.provider_model.Provider']:
        """Return all providers for namespace."""
        db = Database.get()
        select = sqlalchemy.select(
            db.provider.c.name.label('provider_name')
        ).select_from(db.provider).join(
            db.namespace, db.provider.c.namespace_id==db.namespace.c.id
        ).where(
            db.namespace.c.namespace==self.name
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            providers = [r._mapping['provider_name'] for r in res]

        return [
            terrareg.provider_model.Provider(namespace=self, name=provider)
            for provider in providers
        ]

    def get_all_modules(self):
        """Return all modules for namespace."""
        db = Database.get()
        select = sqlalchemy.select(
            db.module_provider.c.module
        ).select_from(db.module_provider).join(
            db.namespace, db.module_provider.c.namespace_id==db.namespace.c.id
        ).where(
            db.namespace.c.namespace == self.name
        ).group_by(
            db.module_provider.c.module
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            modules = [r._mapping['module'] for r in res]

        return [
            Module(namespace=self, name=module)
            for module in modules
        ]

    def delete(self):
        """Delete namespace"""
        # Check for any modules in the namespace
        if self.get_all_modules():
            raise NamespaceNotEmptyError("Namespace cannot be deleted as it contains modules")

        if self.get_all_providers():
            raise NamespaceNotEmptyError("Namespace cannot be deleted as it contains providers")

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.NAMESPACE_DELETE,
            object_type=self.__class__.__name__,
            object_id=self.name,
            old_value=None, new_value=None
        )

        # Delete any permissions associated with the namespace
        for permission in UserGroupNamespacePermission.get_permissions_by_namespace(namespace=self):
            permission.delete(create_audit_event=False)

        # Delete any redirects
        NamespaceRedirect.delete_by_namespace(self)

        # Delete namespace
        db = Database.get()
        delete = sqlalchemy.delete(db.namespace).where(db.namespace.c.id==self.pk)
        with db.get_connection() as conn:
            conn.execute(delete)

    def create_provider_data_directory(self):
        """Create data directory for providers"""
        # Check if directory exists
        pass

    def get_module_custom_links(self):
        """Obtain module links that are applicable to namespace"""
        links = filter(
            lambda x: x.get('namespaces', None) is None or self.name in x.get('namespaces', []),
            json.loads(terrareg.config.Config().MODULE_LINKS))
        return links


class GpgKey:
    """Creates and manages GPG Keys"""

    @classmethod
    @contextlib.contextmanager
    def _get_gpg_object(cls, ascii_armor: str):
        """Obtain ascii object"""
        with tempfile.TemporaryDirectory() as temp_dir:
            gpg = gnupg.GPG(gnupghome=temp_dir, keyring=None, use_agent=False)
            imported_key = gpg.import_keys(key_data=ascii_armor)
            yield (gpg, imported_key)

    @classmethod
    def _get_gpg_object_from_ascii_armor(cls, ascii_armor: str):
        """Validate ASCII armor and generate GPG object"""
        with cls._get_gpg_object(ascii_armor=ascii_armor) as (_, imported_key):
            return imported_key

    @classmethod
    def get_by_namespace(cls, namespace) -> List['GpgKey']:
        """Obtain GPG Keys for given namespace"""
        db = Database.get()
        select = sqlalchemy.select(
            db.gpg_key.c.id
        ).select_from(
            db.gpg_key
        ).where(
            db.gpg_key.c.namespace_id==namespace.pk
        )

        with db.get_connection() as conn:
            rows = conn.execute(select).fetchall()

        return [
            cls(pk=row._mapping["id"])
            for row in rows
        ]

    @classmethod
    def get_by_id_and_namespace(cls, id_, namespace) -> Union[None, 'GpgKey']:
        """Get GPG key by key id"""
        db = Database.get()
        select = sqlalchemy.select(
            db.gpg_key.c.id
        ).select_from(
            db.gpg_key
        ).where(
            db.gpg_key.c.id==id_,
            db.gpg_key.c.namespace_id==namespace.pk
        )

        with db.get_connection() as conn:
            row = conn.execute(select).fetchone()

        if row:
            return cls(pk=row._mapping['id'])
        return None

    @classmethod
    def get_by_fingerprint(cls, fingerprint) -> Union['GpgKey', None]:
        """Get GPG key by fingerprint"""
        db = Database.get()
        select = sqlalchemy.select(
            db.gpg_key.c.id
        ).select_from(
            db.gpg_key
        ).where(
            db.gpg_key.c.fingerprint==fingerprint
        )

        with db.get_connection() as conn:
            row = conn.execute(select).fetchone()

        if row:
            return cls(pk=row._mapping['id'])
        return None

    @classmethod
    def create(cls, namespace, ascii_armor) -> 'GpgKey':
        """Create GPG key"""
        fingerprint = None
        if isinstance(ascii_armor, str):
            ascii_armor = ascii_armor.strip()
            if ascii_armor:
                # Validate ascii armor
                gpg_key = cls._get_gpg_object_from_ascii_armor(ascii_armor)
                if gpg_key.returncode == 0 and len(gpg_key.fingerprints) == 1:
                    fingerprint = gpg_key.fingerprints[0]

        if not fingerprint:
            raise InvalidGpgKeyError("GPG key provided is invalid or could not be read")

        # Ensure that there is not already GPG key with the same fingerprint
        duplicate_gpg_key = cls.get_by_fingerprint(fingerprint)
        if duplicate_gpg_key:
            raise DuplicateGpgKeyError("A duplicate GPG key exists with the same fingerprint")

        pk = cls.create_db_row(
            namespace=namespace,
            ascii_armor=ascii_armor,
            fingerprint=fingerprint,
            key_id=fingerprint[-16:]
        )

        obj = cls(pk=pk)

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.GPG_KEY_CREATE,
            object_type=obj.__class__.__name__,
            object_id=obj.pk,
            old_value=None, new_value=None
        )

        return obj

    @classmethod
    def create_db_row(cls, namespace, ascii_armor, fingerprint, key_id) -> int:
        """Create instance of GPG key in database"""
        db = Database.get()
        gpg_key_insert = db.gpg_key.insert().values(
            namespace_id=namespace.pk,
            ascii_armor=Database.encode_blob(ascii_armor),
            fingerprint=fingerprint,
            key_id=key_id,
            created_at=datetime.datetime.now(),
            updated_at=datetime.datetime.now(),
        )
        with db.get_connection() as conn:
            res = conn.execute(gpg_key_insert)
        return res.inserted_primary_key[0]

    @property
    def pk(self):
        """Return primary key of object"""
        return self._pk

    @property
    def namespace(self):
        """Return namespace for object"""
        return Namespace.get_by_pk(self._get_db_row()._mapping['namespace_id'])

    @property
    def ascii_armor(self):
        """Return ascii_armor for gpg key"""
        return Database.decode_blob(self._get_db_row()._mapping['ascii_armor'])

    @property
    def key_id(self):
        """Return Key ID for GPG key"""
        return self._get_db_row()._mapping['key_id']

    @property
    def fingerprint(self):
        """Return Key ID for GPG key"""
        return self._get_db_row()._mapping['fingerprint']

    def __init__(self, pk):
        """Store member variables"""
        self._pk = pk
        self._cache_db_row = None

    def _get_db_row(self):
        """Return database row for module details."""
        if self._cache_db_row is None:
            db = Database.get()
            select = sqlalchemy.select(db.gpg_key).where(
                db.gpg_key.c.id == self.pk
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._cache_db_row = res.fetchone()

        return self._cache_db_row

    def get_all_provider_versions(self) -> List['terrareg.provider_version_model.ProviderVersion']:
        """Obtain list of provider versions that reference the GPG key"""
        db = Database.get()
        with db.get_connection() as conn:
            res = conn.execute(
                sqlalchemy.select(
                    db.provider_version.c.id
                ).select_from(
                    db.provider_version
                ).where(db.provider_version.c.gpg_key_id==self.pk)
            ).all()
            return [
                terrareg.provider_version_model.ProviderVersion.get_by_pk(pk=row._mapping['id'])
                for row in res
            ]

    def verify_data_signature(self, signature: bytes, data: bytes):
        """Check if GPG key matches signature"""
        with self._get_gpg_object(ascii_armor=self.ascii_armor) as (gpg_object, _):
            with tempfile.NamedTemporaryFile() as sig_fh:
                sig_fh.write(signature)
                sig_fh.flush()
                res = gpg_object.verify_data(sig_filename=sig_fh.name, data=data)
                return res.valid

    def delete(self):
        """Delete GPG key"""
        if self.get_all_provider_versions():
            raise GpgKeyInUseError('Cannot delete GPG key as it is used by provider versions')

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.GPG_KEY_DELETE,
            object_type=self.__class__.__name__,
            object_id=self.pk,
            old_value=None, new_value=None
        )
        db = Database.get()
        gpg_key_delete = db.gpg_key.delete().where(
            db.gpg_key.c.id == self.pk
        )
        with db.get_connection() as conn:
            conn.execute(gpg_key_delete)

    def get_api_data(self):
        """Return API data for model"""
        return {
            "type": "gpg-keys",
            "id": str(self.pk),
            "attributes": {
                "ascii-armor": self.ascii_armor,
                "created-at": self._get_db_row()._mapping['created_at'].isoformat(),
                "key-id": self.key_id,
                "namespace": self.namespace.name,
                "source": "",
                "source-url": None,
                "trust-signature": "",
                "updated-at": self._get_db_row()._mapping['updated_at'].isoformat()
            }
        }

class Module(object):

    @staticmethod
    def _validate_name(name):
        """Validate name of module"""
        if not re.match(r'^[0-9a-zA-Z][0-9a-zA-Z-_]*[0-9A-Za-z]$', name):
            raise InvalidModuleNameError('Module name is invalid')

    @property
    def name(self):
        """Return name."""
        return self._name

    @property
    def base_directory(self):
        """Return base directory."""
        return safe_join_paths(self._namespace.base_directory, self._name)

    @property
    def namespace(self):
        """Return namespace of module"""
        return self._namespace

    def __init__(self, namespace: Namespace, name: str):
        """Validate name and store member variables."""
        self._validate_name(name)
        self._namespace = namespace
        self._name = name

    def get_view_url(self):
        """Return view URL"""
        return '{namespace_url}/{module}'.format(
            namespace_url=self._namespace.get_view_url(resource_type=terrareg.registry_resource_type.RegistryResourceType.MODULE),
            module=self.name
        )

    def get_providers(self):
        """Return module providers for module."""
        db = Database.get()
        select = sqlalchemy.select(
            db.module_provider.c.provider
        ).select_from(
            db.module_provider
        ).join(
            db.namespace,
            db.module_provider.c.namespace_id==db.namespace.c.id
        ).where(
            db.namespace.c.namespace == self._namespace.name,
            db.module_provider.c.module == self.name
        ).group_by(
            db.module_provider.c.provider
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            providers = [r._mapping['provider'] for r in res]

        return [
            ModuleProvider(module=self, name=provider)
            for provider in providers
        ]


class ModuleDetails:
    """Object to store common details between root module, submodules and examples."""

    @classmethod
    def create(cls):
        """Create instance of object in database."""
        # Create module details row
        db = Database.get()
        module_details_insert = db.module_details.insert().values()
        with db.get_connection() as conn:
            insert_res = conn.execute(module_details_insert)

        return cls(id=insert_res.inserted_primary_key[0])

    @property
    def pk(self):
        """Return ID of module details row."""
        return self._id

    @property
    def terraform_docs(self):
        """Return terraform_docs column"""
        if self._get_db_row():
            return self._get_db_row()._mapping['terraform_docs']
        return None

    @property
    def readme_content(self):
        """Return readme_content column"""
        if self._get_db_row():
            return self._get_db_row()._mapping['readme_content']
        return None

    @property
    def tfsec(self):
        """Return tfsec data."""
        # If module scanning is disabled, do not return the tfsec output
        if (terrareg.config.Config().ENABLE_SECURITY_SCANNING and
                self._get_db_row() is not None and
                self._get_db_row()._mapping['tfsec']):
            return json.loads(self._get_db_row()._mapping['tfsec'])
        return {'results': None}

    @property
    def infracost(self):
        """Return Infracost data."""
        db_row = self._get_db_row()
        if (db_row is not None and
                db_row._mapping['infracost']):
            return json.loads(db_row._mapping['infracost'])
        return {}

    @property
    def terraform_graph(self):
        """Return decoded terraform graph data."""
        db_row = self._get_db_row()
        if db_row and db_row._mapping["terraform_graph"]:
            return Database.decode_blob(db_row._mapping["terraform_graph"])
        return None

    def get_graph_json(self, full_resource_names=False, full_module_names=False):
        """Return graph JSON for resources."""
        terraform_graph = self.terraform_graph
        if not terraform_graph:
            return None

        # Generate NX graph from terraform graphviz output
        graph = pygraphviz.AGraph(terraform_graph)
        nx_graph = nx.nx_agraph.from_agraph(graph)

        infracost = self.infracost
        resource_costs = {}
        remove_item_iteration_re = re.compile(r'\[[^\]]+\]')
        if infracost:
            for resource in self.infracost["projects"][0]["breakdown"]["resources"]:
                if not resource["monthlyCost"]:
                    continue

                name = remove_item_iteration_re.sub("", resource["name"])
                if name not in resource_costs:
                    resource_costs[name] = 0
                resource_costs[name] += round((float(resource["monthlyCost"]) * 12), 2)

        module_var_output_local_re = re.compile(r'^(module\.[^\.]+\.)+(var|local|output)\.[^\.]+$')
        # Capture modules resources, such as:
        # module.module1
        # module.module1.module.module2
        module_re = re.compile(r'^(?:module\.[^\.]+\.)*(?:module\.([^\.]+))$')
        # Capture data resources, such as:
        # data.aws_s3_bucket.test
        # module.module1.data.aws_s3_bucket.test
        # module.module1.module.module2.data.aws_s3_bucket.test
        data_re = re.compile(r'^((?:module\.[^\.]+\.)+)data\.([^\.]+)\.([^\.])+$')
        # Capture resources, such as:
        # aws_s3_bucket.test
        # module.module1.aws_s3_bucket.test
        # module.module1.module.module2.aws_s3_bucket.test
        resource_re = re.compile(r'^((?:module\.[^\.]+\.)*)([^\.]+)\.([^\.]+)$')

        # Store node renames, to be renamed after initial iteration
        renames = {}
        # Store nodes to be removed
        to_remove = []
        # Store labels to be pushed to graph JSON
        labels = {}
        # Store type mappings for determine node attributes
        type_mapping = {}
        # Store parents of attributes to modules, used for
        # parent mapping in JSON
        parents = {}

        def remove_node(node):
            """Add a node to the remove_nodes list, if they are not already present"""
            if node not in to_remove:
                to_remove.append(node)

        for node_label in nx_graph.nodes:
            # Remove leading '[root] ' name and expand/close suffices from node names
            name = node_label.replace('[root] ', '').replace(' (expand)', '').replace(' (close)', '')

            # Check for root vars, outputs and locals
            if name.startswith('output.') or name.startswith('var.') or name.startswith('local.'):
                remove_node(node_label)

            # Remove any module vars/outputs/locals
            elif module_var_output_local_re.match(name):
                remove_node(node_label)

            # handle all other nodes
            else:
                # Rename to shortened name
                renames[node_label] = name

                # Match node name to type regexes
                module_match = module_re.match(name)
                resource_match = resource_re.match(name)
                data_match = data_re.match(name)

                # Create labels and type mapping
                if name == "root":
                    # Match root module
                    labels[name] = "Root Module"
                    type_mapping[name] = "module"

                # Match submodules
                elif module_match:
                    if full_module_names:
                        labels[name] = name
                    else:
                        labels[name] = module_match.group(1)

                    type_mapping[name] = "module"

                elif data_match:
                    type_mapping[name] = "data"
                    parents[name] = data_match.group(1).strip(".") or "root"

                    if full_resource_names:
                        labels[name] = name
                    else:
                        labels[name] = f"(data) {data_match.group(2)}.{data_match.group(3)}"

                # Ensure resource RE is performed last,
                # as this could also match module_re
                elif resource_match:
                    type_mapping[name] = "resource"
                    if full_resource_names:
                        labels[name] = name
                    else:
                        labels[name] = f"{resource_match.group(2)}.{resource_match.group(3)}"

                    # Add cost to label, if available
                    if name in resource_costs:
                        labels[name] += f" (${resource_costs[name]}/year)"
                    parents[name] = resource_match.group(1).strip(".") or "root"

                # Discard any unrecognised types
                else:
                    remove_node(name)
                    print("Unable to match node to type", name)

        # Perform rename of nodes
        nx_graph = nx.relabel_nodes(nx_graph, renames)

        # Remove any nodes marked for removal
        for node in to_remove:
            nx_graph.remove_node(node)

        # Convert to JSON for cytoscape
        cytoscape_json = {
            "nodes": [],
            "edges": []
        }

        for node in nx_graph.nodes:
            data = {
                "id": node,
                "label": labels.get(node),
                "child_count": list(parents.values()).count(node)
            }

            style = {}
            if type_mapping[node] == "module":
                style = {
                    'color': '#000000',
                    'background-color': '#F8F7F9',
                    'font-weight': 'bold',
                    'text-valign': 'top',
                }
            # Add red outline to resources that have an associated cost
            if node in resource_costs:
                style['border-style'] = 'solid'
                style['border-width'] = '2px'
                style['border-color'] = 'red'

            # Add parent if available
            parent = parents.get(node, None)
            if parent:
                data["parent"] = parent

            cytoscape_json["nodes"].append({
                "data": data,
                "style": style
            })

        # Add edges to graph
        seen_module_links = []
        for edge in nx_graph.edges:
            # Only add edges for module-module links
            if (type_mapping[edge[0]] == "module" and type_mapping[edge[1]] == "module" and
                    # Only link modules in one direction, where module is a sub-module of another,
                    # to avoid links in both directions
                    edge[0] in edge[1]):
                # Mark module as having been seen in edges
                seen_module_links.append(edge[1])

                cytoscape_json["edges"].append({
                    "data": {
                        "id": f"{edge[0]}.{edge[1]}",
                        "source": edge[0],
                        "target": edge[1]
                    },
                    "classes": [
                        f"{type_mapping[edge[0]]}-{type_mapping[edge[1]]}"
                    ]
                })

        # Iterate through all modules...
        for module, type_mapping in type_mapping.items():
            if type_mapping == "module":
                # If a module link has not already been seen,
                # add a link to root module
                if module not in seen_module_links and module != "root":
                    cytoscape_json["edges"].append({
                        "data": {
                            "id": f"root.{module}",
                            "source": module,
                            "target": "root"
                        },
                        "classes": [
                            f"{module}-root"
                        ]
                    })

        return cytoscape_json

    @property
    def terraform_version(self):
        """Return terraform version output"""
        db_row = self._get_db_row()
        if db_row and db_row._mapping["terraform_version"]:
            data = Database.decode_blob(db_row._mapping["terraform_version"])
            if data:
                try:
                    return json.loads(data)
                except:
                    pass
        return None

    @property
    def terraform_modules(self):
        """Return terraform modules output"""
        db_row = self._get_db_row()
        data = None
        if db_row and db_row._mapping["terraform_modules"]:
            data = Database.decode_blob(db_row._mapping["terraform_modules"])
            if data:
                try:
                    data = json.loads(data)
                    if isinstance(data, dict) and "Modules" in data and isinstance(data["Modules"], list):
                        data["Modules"] = sorted(data.get("Modules", []), key=lambda x: x.get("Key"))
                except:
                    pass
        return data

    def __init__(self, id: int):
        """Store member variables."""
        self._id = id
        self._cache_db_row = None

    def _get_db_row(self):
        """Return database row for module details."""
        if self._cache_db_row is None:
            db = Database.get()
            select = sqlalchemy.select(db.module_details).where(
                db.module_details.c.id == self.pk
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._cache_db_row = res.fetchone()

        return self._cache_db_row

    def get_db_where(self, db: Database, statement):
        """Return DB where statement"""
        return statement.where(
            db.module_details.c.id == self.pk
        )

    def update_attributes(self, **kwargs):
        """Update DB row."""
        # Check for any blob and encode the values
        for kwarg in kwargs:
            if kwarg in ['readme_content', 'terraform_docs', 'tfsec', 'infracost',
                         'terraform_graph', 'terraform_modules', 'terraform_version']:
                kwargs[kwarg] = Database.encode_blob(kwargs[kwarg])

        db = Database.get()
        update = self.get_db_where(
            db=db, statement=db.module_details.update()
        ).values(**kwargs)
        with db.get_connection() as conn:
            conn.execute(update)

        # Remove cached DB row
        self._cache_db_row = None

    def delete(self):
        """Delete from database."""
        assert self.pk is not None
        db = Database.get()

        with db.get_connection() as conn:
            # Delete module details from module_details table
            delete_statement = db.module_details.delete().where(
                db.module_details.c.id == self.pk
            )
            conn.execute(delete_statement)


class ProviderLogo:

    INFO = {
        'aws': {
            'source': '/static/images/PB_AWS_logo_RGB_stacked.547f032d90171cdea4dd90c258f47373c5573db5.png',
            'tos': 'Amazon Web Services, AWS, the Powered by AWS logo are trademarks of Amazon.com, Inc. or its affiliates.',
            'alt': 'Powered by AWS Cloud Computing',
            'link': 'https://aws.amazon.com/'
        },
        'gcp': {
            'source': '/static/images/gcp.png',
            'tos': 'Google Cloud and the Google Cloud logo are trademarks of Google LLC.',
            'alt': 'Google Cloud',
            'link': 'https://cloud.google.com/'
        },
        'null': {
            'source': '/static/images/null.png',
            'tos': ' ',
            'alt': 'Null Provider',
            'link': '#'
        },
        'datadog': {
            'source': '/static/images/dd_logo_v_rgb.png',
            'tos': 'All \'Datadog\' modules are designed to work with Datadog. Modules are in no way affiliated with nor endorsed by Datadog Inc.',
            'alt': 'Works with Datadog',
            'link': 'https://www.datadoghq.com/'
        },
        'consul': {
            'source': '/static/images/consul.png',
            'tos': 'All \'Consul\' modules are designed to work with HashiCorp Consul. Terrareg and modules hosted within it are in no way affiliated with, nor endorsed by, HashiCorp. HashiCorp, HashiCorp Consul and the HashiCorp Consul logo are trademarks of HashiCorp.',
            'alt': 'Hashicorp Consul',
            'link': '#'
        },
        'nomad': {
            'source': '/static/images/nomad.png',
            'tos': 'All \'Nomad\' modules are designed to work with HashiCorp Nomad. Terrareg and modules hosted within it are in no way affiliated with, nor endorsed by, HashiCorp. HashiCorp, HashiCorp Nomad and the HashiCorp Nomad logo are trademarks of HashiCorp.',
            'alt': 'Hashicorp Nomad',
            'link': '#'
        },
        'vagrant': {
            'source': '/static/images/vagrant.png',
            'tos': 'All \'Vagrant\' modules are designed to work with HashiCorp Vagrant. Terrareg and modules hosted within it are in no way affiliated with, nor endorsed by, HashiCorp. HashiCorp, HashiCorp Vagrant and the HashiCorp Vagrant logo are trademarks of HashiCorp.',
            'alt': 'Hashicorp Vagrant',
            'link': '#'
        },
        'vault': {
            'source': '/static/images/vault.png',
            'tos': 'All \'Vault\' modules are designed to work with HashiCorp Vault. Terrareg and modules hosted within it are in no way affiliated with, nor endorsed by, HashiCorp. HashiCorp, HashiCorp Vault and the HashiCorp Vault logo are trademarks of HashiCorp.',
            'alt': 'Hashicorp Vault',
            'link': '#'
        }
    }

    @staticmethod
    def get_all():
        """Return all provider logos"""
        return [
            ProviderLogo(provider)
            for provider in ProviderLogo.INFO
        ]

    def __init__(self, provider):
        """Store details and provider."""
        self._provider = provider
        self._details = ProviderLogo.INFO.get(provider, None)
        if self._details is not None:
            # Ensure required attributes exist for logo
            for attr in ['source', 'tos', 'alt', 'link']:
                assert attr in self._details and self._details[attr]

    @property
    def provider(self):
        """Return name of provider"""
        return self._provider

    @property
    def exists(self):
        """Determine whether logo exists."""
        return self._details is not None

    @property
    def source(self):
        """Return logo source URL."""
        return self._details['source'] if self._details is not None else None

    @property
    def tos(self):
        """Return logo terms of service."""
        return self._details['tos'] if self._details is not None else None

    @property
    def alt(self):
        """Return logo image alt text."""
        return self._details['alt'] if self._details is not None else None

    @property
    def link(self):
        """Return logo image link URL."""
        return self._details['link'] if self._details is not None else None


class ModuleProviderRedirect(object):
    """Redirect objects for providing redirects after a module provider name, provider or namespace is changed."""

    @classmethod
    def create(cls, module_provider, original_namespace, original_name, original_provider):
        """Create instance of object in database."""
        # Create module provider redirect
        db = Database.get()
        module_provider_redirect_insert = db.module_provider_redirect.insert().values(
            module_provider_id=module_provider.pk,
            namespace_id=original_namespace.pk,
            module=original_name,
            provider=original_provider
        )
        with db.get_connection() as conn:
            conn.execute(module_provider_redirect_insert)

    @classmethod
    def get_module_provider_by_original_details(cls, namespace, module, provider, case_insensitive=False):
        """Get namespace redirect by name"""
        db = Database.get()
        # Obtain targetted module provider and it's namespace details
        # using ID from module provider redirect table,
        # filtering by original namespace ID, module and provider
        select = sqlalchemy.select(
            db.module_provider.c.module,
            db.module_provider.c.provider,
            db.namespace.c.namespace
        ).select_from(
            db.module_provider_redirect
        ).join(
            db.module_provider,
            db.module_provider_redirect.c.module_provider_id==db.module_provider.c.id
        ).join(
            db.namespace,
            db.module_provider.c.namespace_id==db.namespace.c.id
        ).where(
            db.module_provider_redirect.c.namespace_id==namespace.pk
        )

        if case_insensitive:
            select = select.where(
                db.module_provider_redirect.c.module==module,
                db.module_provider_redirect.c.provider==provider
            )
        else:
            select = select.where(
                db.module_provider_redirect.c.module.like(module),
                db.module_provider_redirect.c.provider.like(provider),
            )

        with db.get_connection() as conn:
            res = conn.execute(select)
            row = res.fetchone()
        if not row:
            return None

        target_namespace = Namespace.get(name=row._mapping['namespace'])
        target_module = Module(namespace=target_namespace, name=row._mapping['module'])
        return ModuleProvider(module=target_module, name=row._mapping['provider'])

    @classmethod
    def get_by_module_provider(cls, module_provider):
        """Get all redirects that point to a given module provider"""
        db = Database.get()
        select = sqlalchemy.select(
            db.module_provider_redirect.c.id
        ).select_from(
            db.module_provider_redirect
        ).where(
            db.module_provider_redirect.c.module_provider_id==module_provider.pk
        )

        with db.get_connection() as conn:
            rows = conn.execute(select).all()

        return [
            cls(pk=row._mapping['id'])
            for row in rows
        ]

    @property
    def module_name(self):
        """Return source module name for redirect"""
        return self._get_db_row()._mapping['module']

    @property
    def provider_name(self):
        """Return source provider name for redirect"""
        return self._get_db_row()._mapping['provider']

    @property
    def namespace_id(self):
        """Return source namespace ID for redirect"""
        return self._get_db_row()._mapping['namespace_id']

    @property
    def namespace(self):
        """Return source namespace ID for redirect"""
        return Namespace.get_by_pk(self._get_db_row()._mapping['namespace_id'])

    @property
    def module_provider_id(self):
        """Return destination module provider id for redirect"""
        return self._get_db_row()._mapping['module_provider_id']

    @property
    def pk(self):
        """Return pk of entity"""
        return self._pk

    @property
    def id(self):
        """User-readable representation of redirect object"""
        return f"{self.namespace.name}/{self.module_name}/{self.provider_name}"

    def __init__(self, pk):
        """Store member variable"""
        self._pk = pk
        self._cache_db_row = self._get_db_row()

    def _get_db_row(self):
        """Return database row for module provider."""
        db = Database.get()
        select = sqlalchemy.select(db.module_provider_redirect).where(
            db.module_provider_redirect.c.id == self._pk
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            data = res.fetchone()
            if not data:
                raise NonExistentModuleProviderRedirectError("Module provider redirect does not exist with the given ID")
            return data

    def delete(self, force=False, internal_force=False, create_audit_event=True):
        """
        Delete module provider redirect.
        Force will override check for whether the module is in use, as supplied by the user.
        Internal force is used to override check, when deleting a module provider.
        """
        if force and not terrareg.config.Config().ALLOW_FORCEFUL_MODULE_PROVIDER_REDIRECT_DELETION:
            raise ModuleProviderRedirectForceDeletionNotAllowedError("Force deletion of module provider redirects is not allowed")

        # Check if module provider redirect is in use
        if not (force or internal_force) and terrareg.analytics.AnalyticsEngine.check_module_provider_redirect_usage(self):
            raise ModuleProviderRedirectInUseError("Module provider redirect is in use, so cannot be deleted without forceful deletion")

        if create_audit_event:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_REDIRECT_DELETE,
                object_type=self.__class__.__name__,
                # ID of the actual module
                object_id=self.id,
                # ID of target module provider
                old_value=self.module_provider_id,
                new_value=None
            )

        # Delete from database
        db = Database.get()
        with db.get_connection() as conn:
            conn.execute(db.module_provider_redirect.delete().where(db.module_provider_redirect.c.id==self.pk))


class ModuleProvider(object):

    @staticmethod
    def _validate_name(name):
        """Validate name of module"""
        if not re.match(r'^[0-9a-z]+$', name):
            raise InvalidModuleProviderNameError('Module provider name is invalid')

        # Check if providers allow-list is enabled
        # and check if name in list of allowed providers
        if terrareg.config.Config().ALLOWED_PROVIDERS and name not in terrareg.config.Config().ALLOWED_PROVIDERS:
            raise ProviderNameNotPermittedError(
                'Provider name is not in the list of alllowed providers.'
            )

    @staticmethod
    def get_total_count(only_published=False):
        """Get total number of module providers."""
        db = Database.get()
        counts = sqlalchemy.select(
            db.namespace.c.namespace,
            db.module_provider.c.module,
            db.module_provider.c.provider
        ).select_from(
            db.module_version
        ).join(
            db.module_provider,
            db.module_version.c.module_provider_id==db.module_provider.c.id
        ).join(
            db.namespace,
            db.module_provider.c.namespace_id==db.namespace.c.id
        )
        if only_published:
            counts = counts.where(
                db.module_version.c.published == True,
                db.module_version.c.beta == False
            )

        counts = counts.group_by(
            db.namespace.c.namespace,
            db.module_provider.c.module,
            db.module_provider.c.provider
        ).subquery()

        select = sqlalchemy.select(sqlalchemy.func.count()).select_from(counts)

        with db.get_connection() as conn:
            res = conn.execute(select)

            return res.scalar()

    @classmethod
    def create(cls, module, name):
        """Create instance of object in database."""
        # Validate module provider name
        cls._validate_name(name)

        # Ensure that there is not already a module provider that exists
        duplicate_provider = ModuleProvider.get(module=module, name=name, include_redirect=True)
        if duplicate_provider:
            # Check if duplicate is a redirect
            if duplicate_provider.name != name or duplicate_provider.module.name != module.name or duplicate_provider.module.namespace.name != module.namespace.name:
                raise DuplicateModuleProviderError("A module provider redirect exists with the same name in the namespace")
            raise DuplicateModuleProviderError("A duplicate module provider exists with the same name in the namespace")

        # Create module provider
        db = Database.get()
        module_provider_insert = db.module_provider.insert().values(
            namespace_id=module._namespace.pk,
            module=module.name,
            provider=name,
            verified=module._namespace.is_auto_verified
        )
        with db.get_connection() as conn:
            conn.execute(module_provider_insert)

        obj = cls(module=module, name=name)

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_CREATE,
            object_type=obj.__class__.__name__,
            object_id=obj.id,
            old_value=None, new_value=None
        )

        return obj

    @classmethod
    def get(cls, module, name, create=False, include_redirect=True):
        """Create object and ensure the object exists."""
        obj = cls(module=module, name=name)

        # If there is no row, the module provider does not exist
        if obj._get_db_row() is None:

            # If set to create and auto module-provider creation
            # is enabled in config, create the module provider
            if create and terrareg.config.Config().AUTO_CREATE_MODULE_PROVIDER:
                cls.create(module=module, name=name)

                return obj

            elif include_redirect:
                # If not creating, attempt to find redirected name
                redirect_module_provider = ModuleProviderRedirect.get_module_provider_by_original_details(
                    namespace=module.namespace,
                    module=module.name,
                    provider=name,
                    case_insensitive=True
                )
                if redirect_module_provider:
                    return redirect_module_provider

            return None

        # Otherwise, return object
        return obj

    def get_logo(self):
        """Return logo for provider."""
        return ProviderLogo(provider=self.name)

    @property
    def name(self):
        """Return name."""
        return self._name

    @property
    def module(self):
        """Return module object of provider"""
        return self._module

    @property
    def db_module_name(self):
        """Return DB module name from database"""
        return self._get_db_row()._mapping["module"]

    @property
    def db_provider_name(self):
        """Return DB module name from database"""
        return self._get_db_row()._mapping["provider"]

    @property
    def id(self):
        """Return ID in form of namespace/name/provider/version"""
        return '{namespace}/{name}/{provider}'.format(
            namespace=self._module._namespace.name,
            name=self._module.name,
            provider=self.name
        )

    @property
    def pk(self):
        """Return database ID of module provider."""
        return self._get_db_row()._mapping['id']

    @property
    def verified(self):
        """Return whether module provider is verified."""
        return self._get_db_row()._mapping['verified']

    @property
    def can_index_by_version(self):
        """Whether the module version can be indexed by version"""
        return '{version}' in self.git_tag_format

    @property
    def git_tag_format(self):
        """Return git tag format"""
        if self._get_db_row()._mapping['git_tag_format']:
            return self._get_db_row()._mapping['git_tag_format']
        # Return default format template for just version
        return '{version}'

    @property
    def git_ref_format(self):
        return 'refs/tags/{}'.format(self.git_tag_format)

    def get_tag_regex(self, source_format):
        """Convert tag formatting string to regex, replacing placeholders"""
        # Hacky method to replace placeholder with temporary string,
        # escape regex characters and then replace temporary string
        # with regex for version
        version_string_does_not_exist = 'th15w1lln3v3rc0m3up1Pr0m1531'
        major_string_does_not_exist = 'th15w1lln3v3rc0m3up1Pr0m1532'
        minor_string_does_not_exist = 'th15w1lln3v3rc0m3up1Pr0m1533'
        patch_string_does_not_exist = 'th15w1lln3v3rc0m3up1Pr0m1534'
        build_string_does_not_exist = 'th15w1lln3v3rc0m3up1Pr0m1535'
        version_re = source_format.format(
            version=version_string_does_not_exist,
            major=major_string_does_not_exist,
            minor=minor_string_does_not_exist,
            patch=patch_string_does_not_exist,
            build=build_string_does_not_exist
        )
        version_re = re.escape(version_re)
        # Add EOL and SOL characters
        version_re = '^{version_re}$'.format(version_re=version_re)
        # Replace temporary string with regex for semantic version
        version_re = version_re.replace(version_string_does_not_exist, r'(?P<version>\d+\.\d+.\d+)')
        version_re = version_re.replace(major_string_does_not_exist, r'(?P<major>\d+)')
        version_re = version_re.replace(minor_string_does_not_exist, r'(?P<minor>\d+)')
        version_re = version_re.replace(patch_string_does_not_exist, r'(?P<patch>\d+)')
        version_re = version_re.replace(build_string_does_not_exist, r'(?P<build>-[a-z0-9]+)')
        # Return compiled regex
        return re.compile(version_re)

    @property
    def tag_ref_regex(self):
        """Return regex match for git ref to match version"""
        return self.get_tag_regex(self.git_ref_format)

    @property
    def archive_git_path(self) -> bool:
        """Return whether archives should only contain the contents of the git_path of the repo"""
        return bool(self._get_db_row()._mapping['archive_git_path'])

    @property
    def git_path(self):
        """Return path of module within git"""
        row_value = self._get_db_row()._mapping['git_path']
        # Strip leading slash or dot-slash
        if row_value:
            # Replace placeholders in git_path
            row_value = row_value.format(
                namespace=self._module._namespace.name,
                module=self._module.name,
                provider=self.name
            )

            # Use safe_join_path twice:
            # - check it doesn't traverse back any paths
            # - remove any relative paths and return absolute path against root
            #   and then trim the leading slash
            safe_join_paths('/test_dir', row_value, allow_same_directory=True)
            row_value = safe_join_paths('/', row_value, allow_same_directory=True)[1:]

        # If git path is empty or is a path for the root directory, return None
        if not row_value:
            return None

        # Otherwise, return the path
        return row_value

    def update_name(self, namespace, module_name, provider_name):
        """Update namespace, module name and/or provider of module"""
        # Validate provider name
        Module._validate_name(module_name)

        # Validate new name
        self._validate_name(provider_name)

        create_redirect = True

        # Ensure a module does not exist with the new name/provider
        duplicate_provider = ModuleProvider.get(module=Module(namespace=namespace, name=module_name), name=provider_name)
        if duplicate_provider:
            # If the module is the current module, but the name
            # is a case change, allow it, but do not create redirect,
            # as module name matching is already case-insensitive
            if duplicate_provider == self and \
                namespace == duplicate_provider.module.namespace and \
                module_name.lower() == duplicate_provider._module._name.lower() and \
                provider_name == duplicate_provider.name:
                create_redirect = False
            else:
                raise DuplicateModuleProviderError("A module/provider already exists with the same name in the namespace")

        # Create audit events for the modifications
        for action, old_value, new_value in [
                [terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_NAMESPACE, self.module.namespace.name, namespace.name],
                [terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_MODULE_NAME, self.module.name, module_name],
                [terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_PROVIDER_NAME, self.name, provider_name]]:
            if old_value != new_value:
                terrareg.audit.AuditEvent.create_audit_event(
                    action=action,
                    object_type=self.__class__.__name__,
                    object_id=self.id,
                    old_value=old_value, new_value=new_value
                )

        # Create redirect to new name
        if create_redirect:
            ModuleProviderRedirect.create(
                module_provider=self,
                original_namespace=self.module.namespace,
                original_name=self.module.name,
                original_provider=self.name
            )

        self.update_attributes(
            namespace_id=namespace.pk,
            module=module_name,
            provider=provider_name,
        )
        new_module = Module(namespace=namespace, name=module_name)
        new_module_provider = ModuleProvider.get(module=new_module, name=provider_name)

        return new_module_provider

    def _get_version_from_version_regex(self, regex, match_value):
        """Return a semantic version from one of the tag version regexes"""
        # Handle empty/None tag_ref
        if not match_value:
            return None

        res = regex.match(match_value)
        if res:
            groups = res.groupdict()
            # If the regex contains a group for the full version,
            # return that as the version
            if 'version' in groups:
                return groups['version']

            # Otherwise, obtain each of the major, minor, patch,
            # defaulting each value to 0.
            # At least one of these will be present, as they
            # are required when setting the git tag format
            return '{major}.{minor}.{patch}'.format(
                major=groups.get('major', 0),
                minor=groups.get('minor', 0),
                patch=groups.get('patch', 0)
            )
        # The git tag format didn't match against the tag,
        # so return None
        return None

    def get_version_from_tag_ref(self, tag_ref):
        """Match tag ref against version number and return actual version number."""
        return self._get_version_from_version_regex(self.tag_ref_regex, tag_ref)

    @property
    def tag_version_regex(self):
        """Return regex match for git ref to match version"""
        return self.get_tag_regex(self.git_tag_format)

    def get_version_from_tag(self, tag):
        """Match tag against version number and return actual version number."""
        return self._get_version_from_version_regex(self.tag_version_regex, tag)

    @property
    def base_directory(self):
        """Return base directory."""
        return safe_join_paths(self._module.base_directory, self._name)

    def __eq__(self, __o):
        """Check if two module providers are the same"""
        if isinstance(__o, self.__class__):
            return self.pk == __o.pk
        return super(ModuleProvider, self).__eq__(__o)

    def __init__(self, module: Module, name: str):
        """Validate name and store member variables."""
        self._validate_name(name)
        self._module = module
        self._name = name
        self._cache_db_row = None

    def get_db_where(self, db, statement):
        """Filter DB query by where for current object."""
        return statement.where(
            db.module_provider.c.id==self.pk
        )

    def _get_db_row(self):
        """Return database row for module provider."""
        if self._cache_db_row is None:
            db = Database.get()
            select = sqlalchemy.select(db.module_provider).join(
                db.namespace,
                db.module_provider.c.namespace_id==db.namespace.c.id
            ).where(
                db.namespace.c.id == self._module._namespace.pk,
                # Use like to be case insensitive in SQLite,
                # since MySQL is case insensitive for '==' operations.
                db.module_provider.c.module.like(self._module.name),
                db.module_provider.c.provider.like(self.name)
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._cache_db_row = res.fetchone()

        return self._cache_db_row

    def delete(self):
        """DELETE module provider, all module version and all associated subversions."""
        # Delete all versions
        for module_version in self.get_versions(include_beta=True, include_unpublished=True):
            module_version.delete()

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_DELETE,
            object_type=self.__class__.__name__,
            object_id=self.id,
            old_value=None, new_value=None
        )

        # Delete any redirects
        for redirect in ModuleProviderRedirect.get_by_module_provider(self):
            redirect.delete(internal_force=True, create_audit_event=False)

        db = Database.get()

        file_storage = terrareg.file_storage.FileStorageFactory().get_file_storage()

        # Remove directory for module provider
        if file_storage.directory_exists(self.base_directory):
            try:
                file_storage.delete_directory(self.base_directory)
            except OSError as exc:
                # Handle OSError which can be caused when
                # files that are not managed by Terrareg
                # exist in the module provider data directory.
                # This is safer than forcefully deleting
                # all data in the directory and should not happen
                # during normal conditions
                print(f'An error occured when attempting to remove module provider directory: {str(exc)}')

        with db.get_connection() as conn:
            # Delete module from module_version table
            delete_statement = db.module_provider.delete().where(
                db.module_provider.c.id == self.pk
            )
            conn.execute(delete_statement)

    def get_git_provider(self):
        """Return the git provider associated with this module provider."""
        if self._get_db_row()._mapping['git_provider_id']:
            return GitProvider.get(id=self._get_db_row()._mapping['git_provider_id'])
        return None

    @property
    def provider_source(self) -> Optional['terrareg.provider_source.base.BaseProviderSource']:
        """Return the provider source associated with this module provider."""
        try:
            row = self._get_db_row()
            provider_source_name = row._mapping['provider_source_name']
            if provider_source_name:
                return terrareg.provider_source.factory.ProviderSourceFactory.get().get_provider_source_by_name(
                    provider_source_name
                )
        except (KeyError, TypeError):
            # Column doesn't exist yet (migration not applied) or row is None
            pass
        return None

    @property
    def provider_source_inheritance_disabled(self) -> bool:
        """Whether provider source inheritance from namespace is disabled."""
        try:
            row = self._get_db_row()
            return row._mapping['provider_source_inheritance_disabled']
        except (KeyError, TypeError):
            # Column doesn't exist yet (migration not applied) or row is None
            return False

    def get_effective_provider_source(self) -> Optional['terrareg.provider_source.base.BaseProviderSource']:
        """
        Get the effective provider source using hierarchical lookup:
        1. ModuleProvider level (provider_source_name)
        2. Namespace level (default_provider_source_name)
        3. None (fallback to basic credentials)
        """
        # Level 1: Check module provider level
        if provider_source := self.provider_source:
            return provider_source

        # Level 2: Check namespace level (only if inheritance is not disabled)
        if not self.provider_source_inheritance_disabled:
            if namespace_provider_source := self._module.namespace.default_provider_source:
                return namespace_provider_source

        # Level 3: No provider source found
        return None

    def update_archive_git_path(self, archive_git_path):
        """Set archive_git_path value"""
        original_value = self._get_db_row()._mapping['archive_git_path']
        if original_value != archive_git_path:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_ARCHIVE_GIT_PATH,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=original_value,
                new_value=archive_git_path
            )
        self.update_attributes(archive_git_path=archive_git_path)

    def update_provider_source(self, provider_source_name):
        """Update the provider source for this module provider.

        Args:
            provider_source_name: Name of provider source to set,
                               empty string to unset, None to leave unchanged
        """
        # If None, no change requested
        if provider_source_name is None:
            return

        # If empty string, unset (set to None in DB)
        if provider_source_name == "":
            new_value = None
        else:
            # Validate provider source exists
            provider_source = terrareg.provider_source.factory.ProviderSourceFactory.get().get_provider_source_by_name(
                provider_source_name
            )
            if provider_source is None:
                raise terrareg.errors.InvalidProviderSourceNameError(
                    f"Provider source '{provider_source_name}' does not exist"
                )
            new_value = provider_source_name

        # Get old value
        try:
            old_value = self._get_db_row()._mapping['provider_source_name']
        except (KeyError, TypeError):
            old_value = None

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_PROVIDER_SOURCE,
            object_type=self.__class__.__name__,
            object_id=self.id,
            old_value=old_value,
            new_value=new_value
        )

        self.update_attributes(provider_source_name=new_value)

    def update_provider_source_inheritance_disabled(self, disabled):
        """Update whether provider source inheritance is disabled.

        Args:
            disabled: True to disable inheritance, False to enable
        """
        # If None, no change requested
        if disabled is None:
            return

        old_value = self.provider_source_inheritance_disabled

        if old_value != disabled:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_PROVIDER_SOURCE_INHERITANCE_DISABLED,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=old_value,
                new_value=disabled
            )

            self.update_attributes(provider_source_inheritance_disabled=disabled)

    def get_git_clone_url(self):
        """Return URL to perform git clone"""
        template = None

        # Check if allowed and module provider has custom git URL
        if (terrareg.config.Config().ALLOW_CUSTOM_GIT_URL_MODULE_PROVIDER and
                self._get_db_row()._mapping['repo_clone_url_template']):
            template = self._get_db_row()._mapping['repo_clone_url_template']

        # Otherwise, check if module provider is configured with git provider
        elif self.get_git_provider():
            template = self.get_git_provider().clone_url_template

        # Return rendered version of template
        if template:
            rendered_url = template.format(
                namespace=self._module._namespace.name,
                module=self._module.name,
                provider=self.name
            )

            return rendered_url

        return None

    def update_attributes(self, **kwargs):
        """Update DB row."""
        db = Database.get()
        update = self.get_db_where(
            db=db, statement=db.module_provider.update()
        ).values(**kwargs)
        with db.get_connection() as conn:
            conn.execute(update)

        # Remove cached DB row
        self._cache_db_row = None

    def update_verified(self, verified):
        """Update verified flag of module provider."""
        if verified in [True, False] and verified != self.verified:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_VERIFIED,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=self.verified,
                new_value=verified
            )
            self.update_attributes(
                verified=verified
            )

    def update_git_provider(self, git_provider: GitProvider):
        """Update git provider associated with module provider."""
        original_git_provider = self.get_git_provider()
        if original_git_provider != git_provider:

            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_GIT_PROVIDER,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=original_git_provider.name if original_git_provider else None,
                new_value=git_provider.name if git_provider else None
            )
        self.update_attributes(
            git_provider_id=(git_provider.pk if git_provider is not None else None)
        )

    def update_git_tag_format(self, git_tag_format):
        """Update git_tag_format."""
        if git_tag_format:
            sanitised_git_tag_format = urllib.parse.quote(git_tag_format, safe=r'/{}@')

            # If tag format was provided, ensured it can be passed with 'format'
            try:
                sanitised_git_tag_format.format(version='1.1.1', major='1', minor='2', patch='3')
                # Ensure either '{version}' placeholder is present, or at least one of
                # '{major}', '{minor}' or '{patch}'
                if ('{version}' not in sanitised_git_tag_format and
                        '{major}' not in sanitised_git_tag_format and
                        '{minor}' not in sanitised_git_tag_format and
                        '{patch}' not in sanitised_git_tag_format):
                    raise ValueError
            except (ValueError, KeyError):
                raise InvalidGitTagFormatError('Invalid git tag format. Must contain one placeholder: {version}, {major}, {minor}, {patch}.')
        else:
            # If not value was provided, default to None
            sanitised_git_tag_format = None

        if sanitised_git_tag_format != self.git_tag_format:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_GIT_TAG_FORMAT,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=self.git_tag_format,
                new_value=sanitised_git_tag_format
            )

        self.update_attributes(git_tag_format=sanitised_git_tag_format)

    def update_git_path(self, git_path):
        """Update git_path attribute"""
        # If git path is not empty or specifies the root directory,
        # check that it doesn't contain relative paths to escape the root directory
        if git_path and git_path != '/':
            # Sanity check path
            safe_join_paths('/somepath/somesubpath', git_path, allow_same_directory=True)

        original_value = self._get_db_row()._mapping['git_path']
        if original_value != git_path:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_GIT_PATH,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=original_value,
                new_value=git_path
            )
        self.update_attributes(git_path=git_path)

    def update_repo_clone_url_template(self, repo_clone_url_template):
        """Update repository URL for module provider."""
        if repo_clone_url_template:
            try:
                converted_template = repo_clone_url_template.format(
                    namespace=self._module._namespace.name,
                    module=self._module.name,
                    provider=self.name)
            except KeyError:
                # KeyError thrown when template value
                # contains a unknown template
                raise RepositoryUrlContainsInvalidTemplateError(
                    'URL contains invalid template value. '
                    'Only the following template values are allowed: {namespace}, {module}, {provider}'
                )

            url = urllib.parse.urlparse(converted_template)
            if not url.scheme:
                raise RepositoryUrlDoesNotContainValidSchemeError(
                    'URL does not contain a scheme (e.g. ssh://)'
                )
            if url.scheme not in ['http', 'https', 'ssh']:
                raise RepositoryUrlContainsInvalidSchemeError(
                    'URL contains an unknown scheme (e.g. https/ssh/http)'
                )
            if not url.hostname:
                raise RepositoryUrlDoesNotContainHostError(
                    'URL does not contain a host/domain'
                )
            if not url.path:
                raise RepositoryUrlDoesNotContainPathError(
                    'URL does not contain a path'
                )
            try:
                int(url.port)
            except ValueError:
                # Value error is thrown when port contains a value, but is
                # not convertible to an int
                raise RepositoryUrlContainsInvalidPortError(
                    'URL contains a invalid port. '
                    'Only use a colon to for specifying a port, otherwise a forward slash should be used.'
                )
            except TypeError:
                # TypeError is thrown when port is None when trying to convert to an int
                pass

            repo_clone_url_template = urllib.parse.quote(repo_clone_url_template, safe=r'\{\}/:@%?=&')

        original_value = self._get_db_row()._mapping['repo_clone_url_template']
        if original_value != repo_clone_url_template:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_GIT_CUSTOM_CLONE_URL,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=original_value,
                new_value=repo_clone_url_template
            )

        self.update_attributes(repo_clone_url_template=repo_clone_url_template)

    def update_repo_browse_url_template(self, repo_browse_url_template):
        """Update browse URL template for module provider."""
        if repo_browse_url_template:

            try:
                GitUrlValidator(repo_browse_url_template).validate(
                    requires_path_placeholder=True,
                    requires_tag_placeholder=True
                )

                converted_template = repo_browse_url_template.format(
                    namespace=self._module._namespace.name,
                    module=self._module.name,
                    provider=self.name,
                    tag='',
                    path='')
            except KeyError:
                # KeyError thrown when template value
                # contains a unknown template
                raise RepositoryUrlContainsInvalidTemplateError(
                    'URL contains invalid template value. '
                    'Only the following template values are allowed: {namespace}, {module}, {provider}, {tag}, {path}'
                )

            url = urllib.parse.urlparse(converted_template)
            if not url.scheme:
                raise RepositoryUrlDoesNotContainValidSchemeError(
                    'URL does not contain a scheme (e.g. https://)'
                )
            if url.scheme not in ['http', 'https']:
                raise RepositoryUrlContainsInvalidSchemeError(
                    'URL contains an unknown scheme (e.g. https/http)'
                )
            if not url.hostname:
                raise RepositoryUrlDoesNotContainHostError(
                    'URL does not contain a host/domain'
                )
            if not url.path:
                raise RepositoryUrlDoesNotContainPathError(
                    'URL does not contain a path'
                )
            try:
                int(url.port)
            except ValueError:
                # Value error is thrown when port contains a value, but is
                # not convertible to an int
                raise RepositoryUrlContainsInvalidPortError(
                    'URL contains a invalid port. '
                    'Only use a colon to for specifying a port, otherwise a forward slash should be used.'
                )
            except TypeError:
                # TypeError is thrown when port is None when trying to convert to an int
                pass

            repo_browse_url_template = urllib.parse.quote(repo_browse_url_template, safe=r'\{\}/:@%?=&')

        original_value = self._get_db_row()._mapping['repo_browse_url_template']
        if original_value != repo_browse_url_template:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_GIT_CUSTOM_BROWSE_URL,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=original_value,
                new_value=repo_browse_url_template
            )

        self.update_attributes(repo_browse_url_template=repo_browse_url_template)

    def update_repo_base_url_template(self, repo_base_url_template):
        """Update browse URL template for module provider."""
        if repo_base_url_template:

            try:
                converted_template = repo_base_url_template.format(
                    namespace=self._module._namespace.name,
                    module=self._module.name,
                    provider=self.name)
            except KeyError:
                # KeyError thrown when template value
                # contains a unknown template
                raise RepositoryUrlContainsInvalidTemplateError(
                    'URL contains invalid template value. '
                    'Only the following template values are allowed: {namespace}, {module}, {provider}'
                )

            url = urllib.parse.urlparse(converted_template)
            if not url.scheme:
                raise RepositoryUrlDoesNotContainValidSchemeError(
                    'URL does not contain a scheme (e.g. https://)'
                )
            if url.scheme not in ['http', 'https']:
                raise RepositoryUrlContainsInvalidSchemeError(
                    'URL contains an unknown scheme (e.g. https/http)'
                )
            if not url.hostname:
                raise RepositoryUrlDoesNotContainHostError(
                    'URL does not contain a host/domain'
                )
            if not url.path:
                raise RepositoryUrlDoesNotContainPathError(
                    'URL does not contain a path'
                )
            try:
                int(url.port)
            except ValueError:
                # Value error is thrown when port contains a value, but is
                # not convertible to an int
                raise RepositoryUrlContainsInvalidPortError(
                    'URL contains a invalid port. '
                    'Only use a colon to for specifying a port, otherwise a forward slash should be used.'
                )
            except TypeError:
                # TypeError is thrown when port is None when trying to convert to an int
                pass

            repo_base_url_template = urllib.parse.quote(repo_base_url_template, safe=r'\{\}/:@%?=&')

        original_value = self._get_db_row()._mapping['repo_base_url_template']
        if original_value != repo_base_url_template:
            terrareg.audit.AuditEvent.create_audit_event(
                action=terrareg.audit_action.AuditAction.MODULE_PROVIDER_UPDATE_GIT_CUSTOM_BASE_URL,
                object_type=self.__class__.__name__,
                object_id=self.id,
                old_value=original_value,
                new_value=repo_base_url_template
            )

        self.update_attributes(repo_base_url_template=repo_base_url_template)

    def get_view_url(self):
        """Return view URL"""
        return '{module_url}/{module}'.format(
            module_url=self._module.get_view_url(),
            module=self.name
        )

    def get_latest_version(self):
        """Return latest published version of module."""
        db = Database.get()
        select = sqlalchemy.select(db.module_version.c.version).select_from(db.module_provider).join(
            db.module_version,
            db.module_provider.c.latest_version_id==db.module_version.c.id
        ).where(
            db.module_provider.c.id==self.pk
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            version = res.fetchone()

        if version is None:
            return None

        return ModuleVersion(module_provider=self, version=version._mapping['version'])

    def calculate_latest_version(self):
        """Obtain all versions of module and sort by semantic version numbers to obtain latest version."""
        db = Database.get()
        select = db.select_module_version_joined_module_provider(
            db.module_version.c.version
        ).where(
            db.module_provider.c.id == self.pk,
            db.module_version.c.published == True,
            db.module_version.c.beta == False
        )
        with db.get_connection() as conn:
            res = conn.execute(select)

            # Convert to list
            rows = [r for r in res]

        # Sort rows by semantic versioning
        rows.sort(key=lambda x: LooseVersion(x._mapping['version']), reverse=True)

        # Ensure at least one row
        if not rows:
            return None

        # Obtain latest row
        return ModuleVersion(module_provider=self, version=rows[0]._mapping['version'])

    def get_versions(self, include_beta=True, include_unpublished=False):
        """Return all module provider versions."""
        db = Database.get()

        select = db.select_module_version_joined_module_provider(
            db.module_version.c.version
        ).where(
            db.module_provider.c.id == self.pk
        )
        # Remove unpublished versions, it not including them
        if not include_unpublished:
            select = select.where(
                db.module_version.c.published == True
            )
        # Remove beta versions if not including them
        if not include_beta:
            select = select.where(
                db.module_version.c.beta == False
            )

        with db.get_connection() as conn:
            res = conn.execute(select)
            module_versions = [
                ModuleVersion(module_provider=self, version=r._mapping['version'])
                for r in res
            ]
        module_versions.sort(
            key=lambda x: LooseVersion(x.version),
            reverse=True
        )
        return module_versions

    def get_api_outline(self):
        """Return dict of basic provider details for API response."""
        try:
            row = self._get_db_row()
        except (KeyError, TypeError):
            row = None

        namespace = self._module._namespace
        result = {
            "id": self.id,
            "namespace": namespace.name,
            "name": self._module.name,
            "provider": self.name,
            "verified": self.verified,
            "trusted": namespace.trusted
        }

        # Add new fields with proper error handling for missing columns
        if row is not None:
            try:
                result["provider_source"] = row._mapping['provider_source_name']
            except KeyError:
                result["provider_source"] = None

            try:
                result["provider_source_inheritance_disabled"] = row._mapping['provider_source_inheritance_disabled']
            except KeyError:
                result["provider_source_inheritance_disabled"] = False
        else:
            result["provider_source"] = None
            result["provider_source_inheritance_disabled"] = False

        result["namespace_default_provider_source"] = namespace.default_provider_source.name if namespace.default_provider_source else None

        return result

    def get_api_details(self, include_beta=True):
        """Return dict of provider details for API response."""
        api_details = self.get_api_outline()
        api_details.update({
            "versions": [v.version for v in self.get_versions(include_beta=include_beta)]
        })
        return api_details

    def get_terrareg_api_details(self):
        """Return dict of module details with additional attributes used by terrareg UI."""
        git_provider = self.get_git_provider()
        # Obtain base API details, but do not include beta versions,
        # as these should not be displayed in the UI
        api_details = self.get_api_details(include_beta=False)
        api_details.update({
            "module_provider_id": self.id,
            "git_provider_id": git_provider.pk if git_provider else None,
            "git_tag_format": self.git_tag_format,
            "git_path": self.git_path,
            "archive_git_path": self.archive_git_path,
            "repo_base_url_template": self._get_db_row()._mapping['repo_base_url_template'],
            "repo_clone_url_template": self._get_db_row()._mapping['repo_clone_url_template'],
            "repo_browse_url_template": self._get_db_row()._mapping['repo_browse_url_template']
        })
        return api_details

    def get_integrations(self):
        """Return integration URL and details"""
        integrations = {
            'import': {
                'method': 'POST',
                'url': f'/v1/terrareg/modules/{self.id}/${{version}}/import',
                'description': 'Trigger module version import',
                'notes': ''
            },
            'hooks_bitbucket': {
                'method': None,
                'url': f'/v1/terrareg/modules/{self.id}/hooks/bitbucket',
                'description': 'Bitbucket hook trigger',
                'notes': ''
            },
            'hooks_github': {
                'method': None,
                'url': f'/v1/terrareg/modules/{self.id}/hooks/github',
                'description': 'Github hook trigger',
                'notes': 'Only accepts `Releases` events, all other events will return an error.',
            },
            'hooks_gitlab': {
                'method': None,
                'url': f'/v1/terrareg/modules/{self.id}/hooks/gitlab',
                'description': 'Gitlab hook trigger',
                'notes': '',
                'coming_soon': True
            },
            'publish': {
                'method': 'POST',
                'url': f'/v1/terrareg/modules/{self.id}/${{version}}/publish',
                'description': 'Mark module version as published',
                'notes': ''
            }
        }
        if terrareg.config.Config().ALLOW_MODULE_HOSTING is not terrareg.config.ModuleHostingMode.DISALLOW:
            integrations['upload'] = {
                'method': 'POST',
                'url': f'/v1/terrareg/modules/{self.id}/${{version}}/upload',
                'description': 'Create module version using source archive',
                'notes': 'Source ZIP file must be provided as data.'
            }
        return integrations


class TfsecResultStatus(Enum):
    """tfsec result status"""

    FAIL = 0
    PASS = 1
    SKIP = 2
    UNSPECIFIED = 'unspecified'


class TerraformSpecsObject(object):
    """Base Terraform object, that has terraform-docs available."""

    @classmethod
    def get(cls, *args, **kwargs):
        """Create object and ensure the object exists."""
        obj = cls(*args, **kwargs)

        # If there is no row, return None
        if obj._get_db_row() is None:
            return None
        # Otherwise, return object
        return obj

    def __init__(self):
        """Setup member variables."""
        self._module_specs = None
        self._tfsec_results = None

    @property
    def module_version(self):
        """Return module version"""
        raise NotImplementedError

    @property
    def path(self):
        """Return module path"""
        raise NotImplementedError

    @property
    def git_path(self):
        """Return path of module within git"""
        raise NotImplementedError

    @property
    def is_submodule(self):
        """Whether object is submodule."""
        raise NotImplementedError

    @property
    def is_example(self):
        """Whether object is an example."""
        return False

    @property
    def pk(self):
        """Return primary key of database row"""
        return self._get_db_row()._mapping['id']

    @property
    def registry_id(self):
        """Return registry path ID (with excludes version)."""
        raise NotImplementedError

    def _get_db_row(self):
        """Must be implemented by object. Return row from DB."""
        raise NotImplementedError

    def get_tfsec_failures(self):
        """Get tfsec failure results"""
        failures = []
        if self._tfsec_results is None:
            module_details = self.module_details
            if module_details is None:
                self._tfsec_results = None
            else:
                self._tfsec_results = module_details.tfsec.get("results", None)

        if self._tfsec_results is None:
            return None

        for result in self._tfsec_results:

            # Only return failed results
            if (TfsecResultStatus(
                        result.get('status', TfsecResultStatus.UNSPECIFIED.value)
                    ) == TfsecResultStatus.FAIL):
                failures.append(result)

        return failures

    def get_usage_example(self, request_domain):
        """Base method to create usage example terraform"""
        source_url, version = self.get_terraform_url_and_version_strings(request_domain=request_domain, module_path=self.path)
        terraform = f"""
module "{self.module_version.module_provider.module.name}" {{
{self.get_source_version_terraform(source_url, version)}

  # Provide variables here\n}}
""".strip()
        return terraform

    def get_source_version_terraform(self, source, version, leading_indentation="  ", trailing_indentation=None):
        """Return terraform"""
        calculated_extra_source_indentation = "  " if version else " "
        if trailing_indentation and len(trailing_indentation) >= len(calculated_extra_source_indentation):
            actual_trailing_indentation = trailing_indentation
        else:
            actual_trailing_indentation = calculated_extra_source_indentation

        terraform = f'{leading_indentation}source{actual_trailing_indentation}= "{source}"'
        if version:
            version_comments = self.module_version.get_terraform_example_version_comment()
            for version_comment in version_comments:
                terraform += f'\n{leading_indentation}# {version_comment}'
            terraform += f'\n{leading_indentation}version{actual_trailing_indentation[1:]}= "{version}"'
        return terraform

    def get_terraform_url_and_version_strings(self, request_domain, module_path):
        """Return terraform source URL and version values for given requested protocol, domain, port and module path"""
        protocol, domain, port = get_public_url_details(fallback_domain=request_domain)

        isHttps = protocol.lower() == "https"

        # Set default port if port is None or empty string, or port matches the default port for the protocol
        isDefaultPort = not port or (str(port) == "443" and isHttps) or (str(port) == "80" and not isHttps)

        # Add protocol for http
        source_url = '' if isHttps else 'http://'
        # Add domain name
        source_url += domain
        # Add port is non-default
        source_url += '' if isDefaultPort else f':{port}'
        # Add /modules URL path if over http
        source_url += '' if isHttps else '/modules'
        source_url += '/'
        # Add example analytics token
        source_url += (
            (terrareg.config.Config().EXAMPLE_ANALYTICS_TOKEN + '__')
            if terrareg.config.Config().EXAMPLE_ANALYTICS_TOKEN and (not terrareg.config.Config().DISABLE_ANALYTICS)
            else ''
        )
        # Add module provider ID
        source_url += self.module_version.module_provider.id
        # Add exact module version, if using http
        source_url += '' if isHttps else f'/{self.module_version.version}'
        # Remove any leading slashes from module_path
        module_path = re.sub(r'^\/+', '', module_path)
        # Add sub-module path, if it exists
        source_url += f'//{module_path}' if module_path else ''

        # Use module version example terraform version string, if HTTPS otherwise provide a None version string, as
        # the version is incorporated into the URL and http downloads don't support 'version' attribute
        version_string = self.module_version.get_terraform_example_version_string() if isHttps else None

        # Return source URL and version
        return source_url, version_string


    def get_module_specs(self):
        """Return module specs"""
        if self._module_specs is None:
            module_specs = {}

            module_details = self.module_details
            if module_details:
                raw_json = Database.decode_blob(module_details.terraform_docs)
                if raw_json:
                    module_specs = json.loads(raw_json)
            self._module_specs = module_specs
        return self._module_specs

    def get_readme_html(self, server_hostname):
        """Replace examples in README and convert readme markdown to HTML"""
        readme_md = self.get_readme_content(sanitise=False)
        if readme_md:
            readme_md = self.replace_source_in_file(
                readme_md, server_hostname)
            readme_html = convert_markdown_to_html(file_name='README.md', markdown_html=readme_md)
            return sanitise_html_content(readme_html, allow_markdown_html=True)
        return None

    @property
    def module_details(self):
        """Return instance of ModuleDetails for object."""
        if self._get_db_row() and self._get_db_row()._mapping['module_details_id']:
            return ModuleDetails(id=self._get_db_row()._mapping['module_details_id'])
        else:
            return None

    def get_readme_content(self, sanitise=True):
        """Get readme contents"""
        module_details = self.module_details
        if module_details:
            content = Database.decode_blob(module_details.readme_content)
            if sanitise:
                content = sanitise_html_content(content)
            return content
        return None

    def get_terraform_inputs(self, html: bool=False):
        """Obtain module inputs"""
        inputs = self.get_module_specs().get('inputs', [])
        # Rewrite variable/output descriptions to use markdown
        for input_ in inputs:
            description = input_.get("description")
            if description:
                if html:
                    description = convert_markdown_to_html(file_name="", markdown_html=description)
                # Always sanitise HTML
                description = sanitise_html_content(text=description, allow_markdown_html=True)
                input_["description"] = description
        return inputs

    def get_terraform_outputs(self, html: bool=False):
        """Obtain module inputs"""
        outputs = self.get_module_specs().get('outputs', [])
        # Rewrite variable/output descriptions to use markdown
        for output in outputs:
            description = output.get("description")
            if description:
                if html:
                    description = convert_markdown_to_html(file_name="", markdown_html=description)
                # Always sanitise HTML
                description = sanitise_html_content(text=description, allow_markdown_html=True)
                output["description"] = description
        return outputs

    def get_terraform_resources(self):
        """Obtain module resources."""
        return self.get_module_specs().get('resources', [])

    def get_terraform_dependencies(self):
        """Obtain module dependencies."""
        depedencies = []
        for submodule in self.get_module_specs().get('modules', []):
            # Ignore any modules that reference local directories
            if submodule.get('source').startswith('./') or submodule.get('source').startswith('../'):
                continue

            depedencies.append({
                "name": submodule.get("name"),
                "source": submodule.get("source"),
                "version": submodule.get("version")
            })

        return depedencies

    def get_terraform_modules(self, recursive=False):
        """Obtain module calls."""
        root_modules = self.get_module_specs().get('modules', [])

        # For the official API, only root modules should be returned
        if not recursive:
            return root_modules

        # Obtain terraform modules JSON content to populate recursive modules
        terraform_modules_data = {}

        module_details = self.module_details
        if module_details:
            terraform_modules_data = module_details.terraform_modules

        pre_existing_modules = {
            module.get("name"): module
            for module in root_modules
        }
        recursive_modules = {}
        if isinstance(terraform_modules_data, dict) and 'Modules' in terraform_modules_data:
            for module in terraform_modules_data['Modules']:
                # If key exists and is not empty (root module)
                if (key := module.get("Key")) and key != "":
                    if key not in pre_existing_modules:
                        recursive_modules[key] = module

        def remove_superfluous_directory_changes_in_path(path):
            """
            Convert path, removing superfluous changes.
            E.g. '.././test/../test2/./' -> '../test2'
            """
            dir_names_found = 0
            keep_parts = []
            for part in path.split('/'):
                # Skip empty path parts
                if not part:
                    continue
                elif part == '.':
                    # If path part is current directly, skip it
                    continue
                elif part == '..':
                    # If a parent directory is found...
                    if dir_names_found:
                        # If a directory is already being called,
                        # remove previous directory from part of path to keep
                        # and skip this one
                        keep_parts.pop()
                        dir_names_found -= 1
                        continue
                else:
                    # Otherwise, if a real directory is found,
                    # mark as having found a real directory
                    dir_names_found += 1
                # Add directory name (or parent directory move, if kept)
                keep_parts.append(part)

            return "/".join(keep_parts)

        def add_child_module(key, module_data, parent_data):
            source_path = module_data.get("Source")
            if parent_data:
                # Handle parent paths that are local paths
                parent_path = parent_data.get("source")
                if parent_path.startswith("./") or parent_path.startswith("../"):
                    # Join paths together to generate child source path
                    source_path = remove_superfluous_directory_changes_in_path(
                        os.path.join(parent_path, source_path))
                    # Prepend with relative path
                    source_path = './' + source_path
                else:
                    # Otherwise, handle remote paths...
                    # Remove any query string params (e.g. github.com/example/test//submodule?ref=v1.1.1)
                    parent_query_string_split = parent_path.split('?')

                    # Split source and sub-directory (e.g. github.com/example/test//submodule/path)
                    parent_path_split = parent_query_string_split[0].split("//")

                    # Get the sub-path, defaulting to root directory
                    parent_sub_path = parent_path_split[1] if len(parent_path_split) == 2 else "./"
                    # Add leading dot if not present
                    if not parent_sub_path.startswith("/"):
                        parent_sub_path = f"/{parent_sub_path}"

                    # Join child path and parent path and remove superfluous directory changes
                    source_path = remove_superfluous_directory_changes_in_path(
                        os.path.join(parent_sub_path, source_path))

                    # Nest child path in full URL
                    source_path = f"{parent_path_split[0]}//{source_path}"
                    # Add query string parameters, if present
                    if len(parent_query_string_split) == 2:
                        source_path = f"{source_path}?{parent_query_string_split[1]}"

            pre_existing_modules[key] = {
                'name': key,
                'source': source_path,
                'version': parent_data.get("version") if parent_data else None,
                'description': parent_data.get("description") if parent_data else None
            }

        # Iterate through keys, sorted, so that parents are processed before
        # child modules
        for recursive_module_key in sorted(recursive_modules.keys()):
            # if module is a child of another module, lookup parents source
            if '.' in recursive_module_key:
                parent_key = '.'.join(recursive_module_key.split('.')[:-1])

                # Lookup parent in main module data
                parent = pre_existing_modules[parent_key] if parent_key in pre_existing_modules else None
                add_child_module(recursive_module_key, recursive_modules[recursive_module_key], parent)


        # Return all values from module
        return [v for v in pre_existing_modules.values()]

    def get_terraform_provider_dependencies(self):
        """Obtain module dependencies."""
        providers = []
        for provider in self.get_module_specs().get('providers', []):

            name_split = provider['name'].split('/')
            # Default to name being the name and Hashicorp
            # as the namespace
            name = provider['name']
            namespace = 'hashicorp'
            if len(name_split) > 1:
                # If name contains slash, assume
                # namespace is the first element
                namespace = name_split[0]
                name = '/'.join(name_split[1:])

            providers.append({
                'name': sanitise_html_content(name),
                'namespace': sanitise_html_content(namespace),
                'source': '',  # This data is not available
                'version': provider['version']
            })
        return providers

    def get_terraform_version_constraints(self):
        """Obtain terraform version requirement"""
        for requirement in self.get_module_specs().get("requirements", []):
            if requirement["name"] == "terraform":
                return requirement["version"]
        return None

    def get_api_module_specs(self, html: bool=False):
        """Return module specs for API."""
        return {
            "path": self.path,
            "readme": self.get_readme_content(),
            "empty": False,
            "inputs": self.get_terraform_inputs(html=html),
            "outputs": self.get_terraform_outputs(html=html),
            "dependencies": self.get_terraform_dependencies(),
            "provider_dependencies": self.get_terraform_provider_dependencies(),
            "resources": self.get_terraform_resources()
        }

    def replace_source_in_file(self, content: str, server_hostname: str):
        """Replace single 'source' line in example/readme files."""
        def callback(match):
            # Convert relative path to absolute
            module_path = os.path.abspath(
                # Since example path does not contain a leading slash,
                # prepend one to perform the abspath relative to root.
                os.path.join('/', self.path, match.group(3))
            )
            # If the path is empty (at root),
            # leave the path blank
            if module_path == '/':
                module_path = ''

            leading_space = match.group(1)
            trailing_space = match.group(2)

            source_url, version_string = self.get_terraform_url_and_version_strings(request_domain=server_hostname, module_path=module_path)

            return (
                '\n' +
                self.get_source_version_terraform(
                    source_url,
                    version_string,
                    leading_indentation=leading_space,
                    trailing_indentation=trailing_space
                ) +
                '\n'
            )

        return re.sub(
            r'\n([ \t]*)source(\s+)=\s+"(\..*)"[ \t]*\n',
            callback,
            content,
            re.MULTILINE
        )


class ModuleVersion(TerraformSpecsObject):

    @staticmethod
    def get_total_count():
        """Get total number of module versions."""
        db = Database.get()
        counts = db.select_module_version_joined_module_provider(
            db.module_version.c.version
        ).group_by(
            db.namespace.c.namespace,
            db.module_provider.c.module,
            db.module_provider.c.provider,
            db.module_version.c.version
        ).subquery()

        select = sqlalchemy.select(sqlalchemy.func.count()).select_from(counts)

        with db.get_connection() as conn:
            res = conn.execute(select)

            return res.scalar()
            
    @staticmethod
    def _validate_version(version):
        """Validate version, checking if version is a beta version."""
        match = re.match(r'^[0-9]+\.[0-9]+\.[0-9]+((?:-[a-z0-9]+(?:\.[a-z0-9]+)*)?)$', version)
        if not match:
            raise InvalidVersionError('Version is invalid')
        return bool(match.group(1))

    @property
    def is_submodule(self):
        """Whether object is submodule."""
        return False

    @property
    def publish_date_display(self):
        """Return display view of date of module published."""
        published_at = self._get_db_row()._mapping['published_at']
        if published_at:
            return published_at.strftime('%B %d, %Y')
        return None

    @property
    def owner(self):
        """Return owner of module."""
        return sanitise_html_content(self._get_db_row()._mapping['owner'])

    @property
    def published(self):
        """Return whether module is published"""
        return bool(self._get_db_row()._mapping['published'])

    @property
    def description(self):
        """Return description."""
        return sanitise_html_content(self._get_db_row()._mapping['description'])

    @property
    def version(self):
        """Return version."""
        return self._version

    @property
    def git_sha(self):
        """Return git SHA of tag"""
        return self._get_db_row()._mapping["git_sha"]

    @property
    def source_git_tag(self):
        """Return git tag used for extraction clone"""
        tag = semantic_version.Version(version_string=self._version)
        return self._module_provider.git_tag_format.format(
            version=self._version,
            major=tag.major,
            minor=tag.minor,
            patch=tag.patch,
            build=tag.build
        )

    @property
    def git_tag_ref(self):
        """Return git tag ref for extraction."""
        tag = semantic_version.Version(version_string=self._version)
        return self._module_provider.git_ref_format.format(
            version=self._version,
            major=tag.major,
            minor=tag.minor,
            patch=tag.patch,
            build=tag.build
        )

    @property
    def base_directory(self):
        """Return base directory."""
        return safe_join_paths(self._module_provider.base_directory, self._version)

    @property
    def source_file_prefix(self):
        """Prefix of source file"""
        return 'source'

    @property
    def archive_name_tar_gz(self):
        """Return name of the archive file"""
        return '{0}.tar.gz'.format(self.source_file_prefix)

    @property
    def archive_name_zip(self):
        """Return name of the archive file"""
        return '{0}.zip'.format(self.source_file_prefix)

    @property
    def archive_path_tar_gz(self):
        """Return full path of the archive file."""
        return safe_join_paths(self.base_directory, self.archive_name_tar_gz)

    @property
    def archive_path_zip(self):
        """Return full path of the archive file."""
        return safe_join_paths(self.base_directory, self.archive_name_zip)

    @property
    def beta(self):
        """Return whether module version is a beta version."""
        return self._get_db_row()._mapping['beta']

    @property
    def path(self):
        """Return module path"""
        # Root module is always empty
        return ''

    @property
    def git_path(self) -> Optional[str]:
        """Return path of module within git"""
        return self._get_db_row()._mapping['git_path']

    @property
    def archive_git_path(self) -> bool:
        """Return whether archives should only contain the contents of the git_path of the repo"""
        return bool(self._get_db_row()._mapping['archive_git_path'])

    @property
    def id(self):
        """Return ID in form of namespace/name/provider/version"""
        return '{provider_id}/{version}'.format(
            provider_id=self._module_provider.id,
            version=self.version
        )

    @property
    def registry_id(self):
        """Return registry path ID (with excludes version)."""
        return self._module_provider.id

    def get_variable_template(self, html: bool=False):
        """Return variable template for module version."""
        raw_json = Database.decode_blob(self._get_db_row()._mapping['variable_template'])
        variables = json.loads(raw_json) if raw_json else []

        # Set default values for each user-defined variable
        for variable in variables:
            variable['required'] = variable.get('required', True)
            variable['type'] = variable.get('type', 'text')
            variable['additional_help'] = sanitise_html_content(variable.get('additional_help', ''))
            variable['quote_value'] = variable.get('quote_value', True)
            variable['default_value'] = variable.get('default_value', None)

        # Detect bad type for variable template and replace
        # with empty array
        if type(variables) is not list:
            variables = []

        if terrareg.config.Config().AUTOGENERATE_USAGE_BUILDER_VARIABLES:
            for input_variable in self.get_terraform_inputs(html=html):
                if input_variable['name'] not in [v['name'] for v in variables]:
                    converted_type = 'text'
                    quote_value = True
                    default_value = input_variable['default']
                    if input_variable['type'] == 'bool':
                        converted_type = 'boolean'
                        quote_value = False
                    elif input_variable['type'].startswith('list('):
                        list_type = re.match(r'list\((.*)\)', input_variable['type'])
                        if list_type and list_type.group(1) == 'number':
                            quote_value = False
                        else:
                            quote_value = True
                        converted_type = 'list'
                    elif input_variable['type'] == 'number':
                        converted_type = 'number'
                        quote_value = False
                    elif input_variable['type'].startswith('map('):
                        converted_type = 'text'
                        quote_value = False

                    variables.append({
                        'name': input_variable['name'],
                        'type': converted_type,
                        'additional_help': input_variable['description'],
                        'quote_value': quote_value,
                        'required': input_variable['required'],
                        'default_value': default_value
                    })
        return variables

    @property
    def module_provider(self):
        """Return module provider"""
        return self._module_provider

    @property
    def module_version(self):
        """Return module version"""
        return self

    @property
    def module_version_files(self):
        """Return list of module version files for module version"""
        db = Database.get()
        select = sqlalchemy.select(db.module_version_file).join(
            db.module_version, db.module_version_file.c.module_version_id==db.module_version.c.id
        ).where(
            db.module_version.c.id==self.pk
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            return res.fetchall()

    @property
    def graph_data_url(self):
        """Return URl for graph data"""
        return f"/v1/terrareg/modules/{self.id}/graph/data"

    @property
    def custom_links(self):
        """Return list of links to be displayed in UI"""
        links = []
        placeholders = {
            'namespace': self._module_provider._module._namespace.name,
            'module': self.module_provider._module.name,
            'provider': self.module_provider.name,
            'version': self._version
        }
        for link in self._module_provider._module._namespace.get_module_custom_links():
            links.append({
                'text': link.get('text', '').format(**placeholders),
                'url': link.get('url', '#').format(**placeholders)
            })
        return links

    @property
    def module_extraction_up_to_date(self):
        """Whether the extracted module version data is up-to-date"""
        return self._get_db_row()._mapping["extraction_version"] == EXTRACTION_VERSION

    @property
    def is_latest_version(self):
        """Return whether the version is the latest version for the module provider"""
        return self._module_provider.get_latest_version() == self

    def __init__(self, module_provider: ModuleProvider, version: str):
        """Setup member variables."""
        self._extracted_beta_flag = self._validate_version(version)
        self._module_provider = module_provider
        self._version = version
        self._cache_db_row = None
        super(ModuleVersion, self).__init__()

    def __eq__(self, __o):
        """Check if two module versions are the same"""
        if isinstance(__o, self.__class__):
            return self.pk == __o.pk
        return super(ModuleVersion, self).__eq__(__o)

    def _get_db_row(self):
        """Get object from database"""
        if self._cache_db_row is None:
            db = Database.get()
            select = sqlalchemy.select(db.module_version).join(
                db.module_provider, db.module_version.c.module_provider_id == db.module_provider.c.id
            ).where(
                db.module_provider.c.id == self._module_provider.pk,
                db.module_version.c.version == self.version
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._cache_db_row = res.fetchone()
        return self._cache_db_row

    def get_terraform_example_version_string(self):
        """Return formatted string of version parameter for example Terraform."""
        # For beta versions, pass an exact version constraint.
        if self.beta or not self.is_latest_version:
            return self.version

        # Generate list of template values for formatting
        major, minor, patch = self.version.split('.')
        kwargs = {'major': major, 'minor': minor, 'patch': patch}
        for i in ['major', 'minor', 'patch']:
            val = int(kwargs[i])
            kwargs['{}_plus_one'.format(i)] = val + 1
            # Default minus_one values to 0, if they are already 0
            kwargs['{}_minus_one'.format(i)] = val - 1 if val > 0 else 0

        # Return formatted example template.
        # Use pre-major configuration for releases < 1.0.0
        if semantic_version.Version(version_string=self._version) < semantic_version.Version(version_string="1.0.0"):
            return terrareg.config.Config().TERRAFORM_EXAMPLE_VERSION_TEMPLATE_PRE_MAJOR.format(
                **kwargs
            )
        return terrareg.config.Config().TERRAFORM_EXAMPLE_VERSION_TEMPLATE.format(
            **kwargs
        )

    def get_terraform_example_version_comment(self):
        """Get comment displayed above version string in Terraform, used for warning about specific versions."""
        if not self.published:
            return ["This version of this module has not yet been published,", "meaning that it cannot yet be used by Terraform"]
        elif self.beta:
            return ["This version of the module is a beta version.", "To use this version, it must be pinned in Terraform"]
        elif not self.is_latest_version:
            return ["This version of the module is not the latest version.", "To use this specific version, it must be pinned in Terraform"]
        return []

    def get_view_url(self):
        """Return view URL"""
        return '{module_provider_url}/{version}'.format(
            module_provider_url=self._module_provider.get_view_url(),
            version=self.version
        )

    def get_git_clone_url(self):
        """Return URL to perform git clone"""
        template = None

        # Check if allowed, and module version has custom git URL
        if (terrareg.config.Config().ALLOW_CUSTOM_GIT_URL_MODULE_VERSION and
                self._get_db_row()._mapping['repo_clone_url_template']):
            template = self._get_db_row()._mapping['repo_clone_url_template']

        # Otherwise, get git clone URL from module provider
        elif self._module_provider.get_git_clone_url():
            template = self._module_provider.get_git_clone_url()

        # Return rendered version of template
        if template:
            rendered_url = template.format(
                namespace=self._module_provider._module._namespace.name,
                module=self._module_provider._module.name,
                provider=self._module_provider.name
            )

            return rendered_url

        return None

    def get_source_download_url(self, request_domain: str, direct_http_request: bool, path: Optional[str]=None):
        """Return URL to download source file."""
        rendered_url = None

        config = terrareg.config.Config()

        # If module hosting is not enforced, attempt to get git clone URL template
        if config.ALLOW_MODULE_HOSTING is not terrareg.config.ModuleHostingMode.ENFORCE:
            rendered_url = self.get_git_clone_url()

        # If a git cone URL template is available, render template and return
        if rendered_url:
            # Check if scheme starts with git::, which is required
            # by Terraform to acknowledge a git repository
            # and add if it not
            parsed_url = urllib.parse.urlparse(rendered_url)
            if not parsed_url.scheme.startswith('git::'):
                rendered_url = 'git::{rendered_url}'.format(rendered_url=rendered_url)

            # Check if git_path has been set and prepend to path, if set.
            path = os.path.join(self.git_path or '', path or '')

            # Check if path is present for module
            if path:

                # Remove any trailing slashes from path
                path = path.lstrip('/').rstrip('/')

                rendered_url = '{rendered_url}//{path}'.format(
                    rendered_url=rendered_url,
                    path=path)

            # Add git ref - if enabled and available, get git commit SHA.
            # Otherwise, fallback to git tag ref
            if terrareg.config.Config().MODULE_VERSION_USE_GIT_COMMIT and self.git_sha:
                ref = self.git_sha
            else:
                ref = self.source_git_tag
            rendered_url = '{rendered_url}?ref={ref}'.format(
                rendered_url=rendered_url,
                ref=ref
            )

            return rendered_url

        # If a git URL is not present, revert to using built-in module hosting
        if config.ALLOW_MODULE_HOSTING is not terrareg.config.ModuleHostingMode.DISALLOW:
            url = f'/v1/terrareg/modules/{self.id}'

            # If authentication is required, generate pre-signed URL
            if not config.ALLOW_UNAUTHENTICATED_ACCESS:
                presign_key = TerraformSourcePresignedUrl.generate_presigned_key(url=url)
                url = f'{url}/{presign_key}'
            
            url += f'/{self.archive_name_zip}'

            # If archive does not contain just the git_path,
            # check if git_path has been set and prepend to path, if set.
            if not self.archive_git_path:
                path = os.path.join(self.git_path or '', path or '')

                # Check if path is present for module
                if path:
                    # Remove any trailing slashes from path
                    path = path.lstrip('/').rstrip('/')

                    url = '{url}//{path}'.format(
                        url=url,
                        path=path)

            # If request is a direct HTTP request,
            # i.e. Terraform has been configured with a HTTP URL
            # and not via the registry protocol, provide a full HTTP
            # URL in redirect rather than a relative URL, as Terraform
            # cannot handle just a path in this mode.
            if direct_http_request:
                protocol, domain, port = get_public_url_details(fallback_domain=request_domain)
                url = f"{protocol}://{domain}:{port}{url}"

            return url

        raise NoModuleDownloadMethodConfiguredError(
            'Module is not configured with a git URL and direct downloads are disabled'
        )

    def get_source_browse_url(self, path=None):
        """Return URL to browse the source doe."""
        template = None

        # Check if allowed, and module version has custom git URL
        if terrareg.config.Config().ALLOW_CUSTOM_GIT_URL_MODULE_VERSION and self._get_db_row()._mapping['repo_browse_url_template']:
            template = self._get_db_row()._mapping['repo_browse_url_template']

        # Otherwise, check if allowed and module provider has custom git URL
        elif (terrareg.config.Config().ALLOW_CUSTOM_GIT_URL_MODULE_PROVIDER and
                self._module_provider._get_db_row()._mapping['repo_browse_url_template']):
            template = self._module_provider._get_db_row()._mapping['repo_browse_url_template']

        # Otherwise, check if module provider is configured with git provider
        elif self._module_provider.get_git_provider():
            template = self._module_provider.get_git_provider().browse_url_template

        # Check if git_path has been set and prepend to path, if set.
        path = os.path.join(self.git_path or '', path or '')

        # Remove any trailing slashes from path
        if path and path.endswith('/'):
            path = path[:-1]

        # Return rendered version of template
        if template:
            validator = GitUrlValidator(template)
            return validator.get_value(
                namespace=self._module_provider._module._namespace.name,
                module=self._module_provider._module.name,
                provider=self._module_provider.name,
                tag=self.source_git_tag,
                # Default path to empty string to avoid
                # adding 'None' to string
                path=path
            )

        return None

    def get_source_base_url(self, path=None):
        """Return URL to view the source repository."""
        template = None

        # Check if allowed, and module version has custom git URL
        if (terrareg.config.Config().ALLOW_CUSTOM_GIT_URL_MODULE_VERSION and
                self._get_db_row()._mapping['repo_base_url_template']):
            template = self._get_db_row()._mapping['repo_base_url_template']

        # Otherwise, check if allowed and module provider has custom git URL
        elif (terrareg.config.Config().ALLOW_CUSTOM_GIT_URL_MODULE_PROVIDER and
                self._module_provider._get_db_row()._mapping['repo_base_url_template']):
            template = self._module_provider._get_db_row()._mapping['repo_base_url_template']

        # Otherwise, check if module provider is configured with git provider
        elif self._module_provider.get_git_provider():
            template = self._module_provider.get_git_provider().base_url_template

        # Return rendered version of template
        if template:
            return template.format(
                namespace=self._module_provider._module._namespace.name,
                module=self._module_provider._module.name,
                provider=self._module_provider.name
            )

        return None

    def publish(self):
        """Publish module version."""
        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.MODULE_VERSION_PUBLISH,
            object_type=self.__class__.__name__,
            object_id=self.id,
            old_value=None,
            new_value=None
        )

        # Mark module version as published
        self.update_attributes(published=True)

        # Calculate latest version will take beta flag into account and will only match
        # the current version if the current version is latest and is capable of being the
        # latest version.
        if (self._module_provider.calculate_latest_version() is not None and
                self._module_provider.calculate_latest_version().version == self.version):
            self._module_provider.update_attributes(latest_version_id=self.pk)

    def get_api_outline(self, target_terraform_version: Optional[str]=None):
        """Return dict of basic version details for API response."""
        row = self._get_db_row()
        api_outline = self._module_provider.get_api_outline()
        api_outline.update({
            "id": self.id,
            "owner": row._mapping['owner'],
            "version": self.version,
            "description": row._mapping['description'],
            "source": self.get_source_base_url(),
            "published_at": row._mapping['published_at'].isoformat() if row._mapping['published_at'] else None,
            "downloads": self.get_total_downloads(),
            "internal": self._get_db_row()._mapping['internal']
        })

        if target_terraform_version is not None:
            api_outline['version_compatibility'] = terrareg.version_constraint.VersionConstraint.is_compatible(
                constraint=self.get_terraform_version_constraints(),
                target_version=target_terraform_version
            ).value
        return api_outline

    def get_total_downloads(self):
        """Obtain total number of downloads for module version."""
        return terrareg.analytics.AnalyticsEngine.get_module_version_total_downloads(
            module_version=self
        )

    def get_api_details(self, target_terraform_version: Optional[str]=None, html: bool=False):
        """Return dict of version details for API response."""
        api_details = self._module_provider.get_api_details()
        api_details.update(self.get_api_outline(target_terraform_version=target_terraform_version))
        api_details.update({
            "root": self.get_api_module_specs(html=html),
            "submodules": [sm.get_api_module_specs() for sm in self.get_submodules()],
            "providers": [p.name for p in self._module_provider._module.get_providers()]
        })
        return api_details

    def get_terrareg_api_details(self, request_domain, target_terraform_version: Optional[str]=None, html: bool=False):
        """Return dict of version details with additional attributes used by terrareg UI."""
        # Obtain module provider terrareg API details
        api_details = self._module_provider.get_terrareg_api_details()

        # Capture versions from module provider API output, as this limits
        # some versions, which are normally displayed in the Terraform APIs
        versions = api_details['versions']

        # Update with API details from the module version
        api_details.update(self.get_api_details(target_terraform_version=target_terraform_version, html=html))

        tab_files = [module_version_file.path for module_version_file in self.module_version_files]
        additional_module_tabs = json.loads(terrareg.config.Config().ADDITIONAL_MODULE_TABS)
        tab_file_mapping = {}
        for tab_config in additional_module_tabs:
            for file in tab_config[1]:
                if file in tab_files:
                    tab_file_mapping[tab_config[0]] = file

        # Update the root API specs to include "modules", as this is not part of the official
        # API spec
        api_details["root"]["modules"] = self.get_terraform_modules(recursive=True)

        source_browse_url = self.get_source_browse_url()
        tfsec_failures = self.get_tfsec_failures()
        api_details.update({
            "published_at_display": self.publish_date_display,
            "display_source_url": source_browse_url if source_browse_url else self.get_source_base_url(),
            "terraform_example_version_string": self.get_terraform_example_version_string(),
            "terraform_example_version_comment": self.get_terraform_example_version_comment(),
            "versions": versions,
            "beta": self.beta,
            "published": self.published,
            "security_failures": len(tfsec_failures) if tfsec_failures is not None else 0,
            "security_results": tfsec_failures,
            "additional_tab_files": tab_file_mapping,
            "custom_links": self.custom_links,
            "graph_url": f"/modules/{self.id}/graph",
            "terraform_version_constraint": self.get_terraform_version_constraints(),
            "module_extraction_up_to_date": self.module_extraction_up_to_date,
            "usage_example": self.get_usage_example(request_domain)
        })
        return api_details

    @contextlib.contextmanager
    def module_create_extraction_wrapper(self):
        """Handle module creation with yield for extraction"""
        should_publish = self.prepare_module()

        yield

        # If module version is replacing a previously published module
        # or auto publish is enabled, publish the module
        if should_publish:
            self.publish()

    def prepare_module(self):
        """
        Handle file upload of module version.

        Returns boolean whether the module should be published after creation.
        """
        should_publish = self._create_db_row()

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.MODULE_VERSION_INDEX,
            object_type=self.__class__.__name__,
            object_id=self.id,
            old_value=None,
            new_value=None
        )
        return should_publish

    def get_db_where(self, db, statement):
        """Filter DB query by where for current object."""
        return statement.where(
            db.module_version.c.module_provider_id == self._module_provider.pk,
            db.module_version.c.version == self.version
        )

    def update_attributes(self, **kwargs):
        """Update attributes of module version in database row."""
        # Check for any blob and encode the values
        for kwarg in kwargs:
            if kwarg in ['variable_template']:
                kwargs[kwarg] = Database.encode_blob(kwargs[kwarg])

        db = Database.get()
        update = self.get_db_where(
            db=db, statement=db.module_version.update()
        ).values(**kwargs)
        with db.get_connection() as conn:
            conn.execute(update)

        # Clear cached DB row
        self._cache_db_row = None

    def delete(self, delete_related_analytics=True):
        """Delete module version and all associated submodules."""
        for example in self.get_examples():
            example.delete()

        for submodule in self.get_submodules():
            submodule.delete()

        if delete_related_analytics:
            terrareg.analytics.AnalyticsEngine.delete_analytics_for_module_version(self)

        # Delete associated module details
        module_details = self.module_details
        if module_details:
            module_details.delete()

        db = Database.get()

        terrareg.audit.AuditEvent.create_audit_event(
            action=terrareg.audit_action.AuditAction.MODULE_VERSION_DELETE,
            object_type=self.__class__.__name__,
            object_id=self.id,
            old_value=None,
            new_value=None
        )

        # Delete archives for module version and version directory
        file_storage = terrareg.file_storage.FileStorageFactory().get_file_storage()
        if file_storage.file_exists(self.archive_path_tar_gz):
            file_storage.delete_file(self.archive_path_tar_gz)
        if file_storage.file_exists(self.archive_path_zip):
            file_storage.delete_file(self.archive_path_zip)

        # @TODO How to handle this
        if file_storage.directory_exists(self.base_directory):
            try:
                file_storage.delete_directory(self.base_directory)
            except OSError as exc:
                # Handle OSError which can be caused when
                # files that are not managed by Terrareg
                # exist in the module version data directory.
                # This is safer than forcefully deleting
                # all data in the directory and should not happen
                # during normal conditions
                print(f'An error occured when attempting to remove module provider directory: {str(exc)}')

        with db.get_connection() as conn:
            # Delete module from module_version table
            delete_statement = db.module_version.delete().where(
                db.module_version.c.id == self.pk
            )
            conn.execute(delete_statement)

            # Invalidate cache for previous DB row
            self._cache_db_row = None

        # Update latest version of parent module
        new_latest_version = self._module_provider.calculate_latest_version()
        self._module_provider.update_attributes(
            latest_version_id=(new_latest_version.pk if new_latest_version is not None else None)
        )

    def _create_db_row(self):
        """
        Insert into database, removing any existing duplicate versions.

        Returns boolean whether the new version should be published
        (depending on previous DB row (if exists) was published or if auto publish is enabled.
        """
        db = Database.get()

        # Delete pre-existing version, if it exists
        old_module_version_pk = None
        previous_version_published = False
        if self._get_db_row():
            # Determine if re-indexing of modules is allowed
            if terrareg.config.Config().MODULE_VERSION_REINDEX_MODE is terrareg.config.ModuleVersionReindexMode.PROHIBIT:
                raise ReindexingExistingModuleVersionsIsProhibitedError(
                    "The module version already exists and re-indexing modules is disabled")

            # If configured to auto re-publish module versions, return
            # the current published state of previous module version
            if terrareg.config.Config().MODULE_VERSION_REINDEX_MODE is terrareg.config.ModuleVersionReindexMode.AUTO_PUBLISH:
                previous_version_published = self.published

            old_module_version_pk = self.pk
            self.delete(delete_related_analytics=False)

        with db.get_connection() as conn:
            # Insert new module into table
            insert_statement = db.module_version.insert().values(
                module_provider_id=self._module_provider.pk,
                version=self.version,
                published=False,
                beta=self._extracted_beta_flag,
                internal=False
            )
            conn.execute(insert_statement)

        # Migrate analytics from old module version ID to new module version
        if old_module_version_pk is not None:
            terrareg.analytics.AnalyticsEngine.migrate_analytics_to_new_module_version(
                old_version_version_pk=old_module_version_pk,
                new_module_version=self)

        return previous_version_published or terrareg.config.Config().AUTO_PUBLISH_MODULE_VERSIONS

    def get_submodules(self):
        """Return list of submodules."""
        db = Database.get()
        select = sqlalchemy.select(db.sub_module).join(db.module_version, db.module_version.c.id == db.sub_module.c.parent_module_version).where(
            db.module_version.c.id == self.pk,
            db.sub_module.c.type == Submodule.TYPE
        )
        with db.get_connection() as conn:
            res = conn.execute(select)

            return [
                Submodule(module_version=self, module_path=r._mapping['path'])
                for r in res
            ]

    def get_examples(self):
        """Return list of submodules."""
        db = Database.get()
        select = sqlalchemy.select(db.sub_module).join(db.module_version, db.module_version.c.id == db.sub_module.c.parent_module_version).where(
            db.module_version.c.id == self.pk,
            db.sub_module.c.type == Example.TYPE
        )
        with db.get_connection() as conn:
            res = conn.execute(select)

            return [
                Example(module_version=self, module_path=r._mapping['path'])
                for r in res
            ]


class BaseSubmodule(TerraformSpecsObject):
    """Base submodule, for submodule and examples from a module version."""

    TYPE = None

    @property
    def graph_data_url(self):
        """Return URl for graph data"""
        return f"/v1/terrareg/modules/{self.module_version.id}/graph/data/{self.TYPE}/{self.path}"

    @classmethod
    def get_by_id(cls, module_version: ModuleVersion, pk: int):
        """Return instance of submodule based on ID of submodule"""
        db = Database.get()
        select = sqlalchemy.select(db.sub_module).where(
            db.sub_module.c.id == pk,
            db.sub_module.c.type == cls.TYPE
        )
        with db.get_connection() as conn:
            row = conn.execute(select).fetchone()
        if row is None:
            return None

        return cls(module_version=module_version, module_path=row._mapping['path'])

    @classmethod
    def create(cls, module_version: ModuleVersion, module_path: str):
        """Create instance of object in database."""
        # Create submodule
        db = Database.get()
        insert_statement = db.sub_module.insert().values(
            parent_module_version=module_version.pk,
            type=cls.TYPE,
            path=module_path
        )
        with db.get_connection() as conn:
            conn.execute(insert_statement)

        # Return instance of object
        return cls(module_version=module_version, module_path=module_path)

    @property
    def pk(self):
        """Return DB primary key."""
        return self._get_db_row()._mapping['id']

    @property
    def path(self):
        """Return module path"""
        return self._module_path

    @property
    def git_path(self):
        """Return path of module within git"""
        # Join git path for root module to path of submodule
        root_module_path = self.module_version.git_path
        if root_module_path:
            return safe_join_paths('/', root_module_path, self.path)[1:]
        else:
            return self.path

    @property
    def id(self):
        """Return ID for module"""
        return '{0}//{1}'.format(self._module_version.id, self.path)

    @property
    def registry_id(self):
        """Return registry path ID (with excludes version)."""
        return '{0}//{1}'.format(self._module_version.registry_id, self.path)

    @property
    def is_submodule(self):
        """Whether object is submodule."""
        return True

    @property
    def module_version(self):
        """Return module version"""
        return self._module_version

    def __init__(self, module_version: ModuleVersion, module_path: str):
        self._module_version = module_version
        self._module_path = module_path
        self._cache_db_row = None
        super(BaseSubmodule, self).__init__()

    def _get_db_row(self):
        """Get object from database"""
        if self._cache_db_row is None:
            db = Database.get()
            select = sqlalchemy.select(db.sub_module).where(
                db.sub_module.c.parent_module_version == self._module_version.pk,
                db.sub_module.c.path == self._module_path,
                db.sub_module.c.type == self.TYPE
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                self._cache_db_row = res.fetchone()
        return self._cache_db_row

    def update_attributes(self, **kwargs):
        """Update DB row."""
        db = Database.get()
        update = db.sub_module.update().where(
            db.sub_module.c.id == self.pk
        ).values(**kwargs)
        with db.get_connection() as conn:
            conn.execute(update)

        # Remove cached DB row
        self._cache_db_row = None

    def delete(self):
        """Delete submodule from DB."""
        # Delete associated module details
        module_details = self.module_details
        if module_details:
            module_details.delete()

        db = Database.get()

        with db.get_connection() as conn:
            delete_statement = db.sub_module.delete().where(
                db.sub_module.c.id == self.pk
            )
            conn.execute(delete_statement)

        # Invalidate DB row cache
        self._cache_db_row = None

    def get_source_browse_url(self):
        """Get formatted source browse URL"""
        return self._module_version.get_source_browse_url(path=self.path)

    def get_source_download_url(self, request_domain: str, direct_http_request: bool):
        """Get formatted source download URL"""
        return self._module_version.get_source_download_url(
            request_domain=request_domain,
            direct_http_request=direct_http_request,
            path=self.path
        )

    def get_view_url(self):
        """Return view URL"""
        return '{module_version_url}/{submodules_type}/{submodule_path}'.format(
            module_version_url=self._module_version.get_view_url(),
            submodules_type=self.TYPE,
            submodule_path=self.path
        )

    def get_terrareg_api_details(self, request_domain):
        """Return dict of submodule details with additional attributes used by terrareg UI."""
        api_details = self.get_api_module_specs()
        source_browse_url = self.get_source_browse_url()
        tfsec_failures = self.get_tfsec_failures()
        terraform_version_constraint = self.get_terraform_version_constraints()
        api_details.update({
            "modules": self.get_terraform_modules(),
            "display_source_url": source_browse_url if source_browse_url else self._module_version.get_source_base_url(),
            "security_failures": len(tfsec_failures) if tfsec_failures is not None else 0,
            "security_results": tfsec_failures,
            "graph_url": f"/modules/{self.module_version.id}/graph/{self.TYPE}/{self.path}",
            "usage_example": self.get_usage_example(request_domain)
        })
        # Only update terraform version constraint if one is defined in the example,
        # otherwise default to root module's constraint
        if terraform_version_constraint:
            api_details["terraform_version_constraint"] = terraform_version_constraint
        return api_details


class Submodule(BaseSubmodule):

    TYPE = 'submodule'


class Example(BaseSubmodule):

    TYPE = 'example'

    @property
    def is_example(self):
        """Whether object is an example."""
        return True

    def get_files(self):
        """Return example files associated with example."""
        db = Database.get()
        select = sqlalchemy.select(db._example_file).where(
            db._example_file.c.submodule_id == self.pk
        )
        with db.get_connection() as conn:
            res = conn.execute(select)
            return [ExampleFile(example=self, path=row._mapping['path']) for row in res]

    def delete(self):
        """Delete any example files and self."""
        # Delete any example files
        for example_file in self.get_files():
            example_file.delete()

        # Call super method to delete self
        super(Example, self).delete()

    def get_terrareg_api_details(self, *args, **kwargs):
        api_details = super(Example, self).get_terrareg_api_details(*args, **kwargs)
        yearly_cost = self.module_details.infracost.get('totalMonthlyCost', None)
        if yearly_cost:
            yearly_cost = "{:.2f}".format(round((float(yearly_cost) * 12), 2))
        api_details['cost_analysis'] = {
            'yearly_cost': yearly_cost
        }
        return api_details


class FileObject:
    """Base file object for example/module file in DB"""

    @staticmethod
    def get_db_table():
        """Return DB table for class"""
        raise NotImplementedError

    @property
    def file_name(self):
        """Return name of file"""
        return self._path.split('/')[-1]

    @property
    def path(self):
        """Return path of example file."""
        return self._path

    def _get_db_row(self):
        """Method to obtain row from database"""
        raise NotImplementedError

    @property
    def pk(self):
        """Get ID from DB row"""
        return self._get_db_row()._mapping['id']

    def get_content(self, sanitise=True):
        """Return content of example file."""
        content = Database.decode_blob(self._get_db_row()._mapping["content"])
        if content and sanitise:
            # Add pre tags before/after to allow for broken tags
            # inside content, e.g. for heredocs
            content = f"<pre>{content}</pre>"

            # Sanitise content
            content = sanitise_html_content(content)

            # Remove encoded 'pre' tags -
            # "&lt;pre&gt;" at start and "&lt;/pre&gt;" after
            content = content[11:][:-12]

        return content

    def __init__(self, path: str):
        """Store identifying data."""
        self._path = path
        self._cache_db_row = None

    def update_attributes(self, **kwargs):
        """Update DB row."""
        # Encode columns that are binary blobs in the database
        for kwarg in kwargs:
            if kwarg in ['content']:
                kwargs[kwarg] = Database.encode_blob(kwargs[kwarg])

        db = Database.get()
        update = self.get_db_table().update().where(
            self.get_db_table().c.id == self.pk
        ).values(**kwargs)
        with db.get_connection() as conn:
            conn.execute(update)

        # Remove cached DB row
        self._cache_db_row = None

    def delete(self):
        """Delete example file from DB."""
        db = Database.get()

        with db.get_connection() as conn:
            delete_statement = db.example_file.delete().where(
                db.example_file.c.id == self.pk
            )
            conn.execute(delete_statement)

        # Invalidate DB row cache
        self._cache_db_row = None


class ExampleFile(FileObject):

    @staticmethod
    def get_db_table():
        """Return DB table for class"""
        db = Database.get()
        return db.example_file

    @classmethod
    def create(cls, example: Example, path: str):
        """Create instance of object in database."""
        # Insert example file into database
        db = Database.get()
        insert_statement = db.example_file.insert().values(
            submodule_id=example.pk,
            path=path
        )
        with db.get_connection() as conn:
            conn.execute(insert_statement)

        # Return instance of object
        return cls(example=example, path=path)

    @staticmethod
    def get_by_path(module_version: ModuleVersion, file_path: str):
        """Return example file object by file path and module version"""
        db = Database.get()
        select = sqlalchemy.select(
            db.example_file.c.submodule_id
        ).select_from(
            db.example_file
        ).join(
            db.sub_module,
            db.example_file.c.submodule_id == db.sub_module.c.id
        ).join(
            db.module_version,
            db.sub_module.c.parent_module_version == db.module_version.c.id
        ).where(
            db.module_version.c.id == module_version.pk,
            db.example_file.c.path == file_path
        )
        with db.get_connection() as conn:
            row = conn.execute(select).fetchone()
        if not row:
            return None

        example = Example.get_by_id(module_version=module_version, pk=row._mapping['submodule_id'])

        if example is None:
            return None

        return ExampleFile(example=example, path=file_path)

    def __init__(self, example: Example, path: str):
        """Store identifying data."""
        self._example = example
        super(ExampleFile, self).__init__(path)

    def __lt__(self, other):
        """Implement less than for sorting example files."""
        # If current file is main, it is always at the top, i.e. least value
        if self.file_name == 'main.tf':
            return True
        # If other file is main.tf, this file is more
        elif other.file_name == 'main.tf':
            return False

        return (self.file_name < other.file_name)

    def _get_db_row(self):
        """Return DB row for git provider."""
        if self._cache_db_row is None:
            db = Database.get()
            # Obtain row from git providers table for git provider.
            select = sqlalchemy.select(db.example_file).where(
                db.example_file.c.submodule_id == self._example.pk,
                db.example_file.c.path == self._path
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                return res.fetchone()
        return self._cache_db_row

    def get_content(self, server_hostname):
        """Return content with source replaced"""
        # Replace source lines that use relative paths
        return self._example.replace_source_in_file(
            content=super(ExampleFile, self).get_content(),
            server_hostname=server_hostname)


class ModuleVersionFile(FileObject):
    """File associated with module version"""

    @classmethod
    def get(cls, module_version: ModuleVersion, path: str):
        """Obtain instance of object, if it exists in the database"""
        module_version_file = cls(module_version=module_version, path=path)
        if module_version_file._get_db_row() is None:
            return None
        return module_version_file

    @staticmethod
    def get_db_table():
        """Return DB table for class"""
        db = Database.get()
        return db.module_version_file

    @classmethod
    def create(cls, module_version: ModuleVersion, path: str):
        """Create instance of object in database."""
        # Insert module file into database
        db = Database.get()
        insert_statement = db.module_version_file.insert().values(
            module_version_id=module_version.pk,
            path=path
        )
        with db.get_connection() as conn:
            conn.execute(insert_statement)

        # Return instance of object
        return cls(module_version=module_version, path=path)

    def __init__(self, module_version: ModuleVersion, path: str):
        """Store identifying data."""
        self._module_version = module_version
        super(ModuleVersionFile, self).__init__(path)

    def _get_db_row(self):
        """Return DB row for git provider."""
        if self._cache_db_row is None:
            db = Database.get()
            select = sqlalchemy.select(db.module_version_file).where(
                db.module_version_file.c.module_version_id == self._module_version.pk,
                db.module_version_file.c.path == self._path
            )
            with db.get_connection() as conn:
                res = conn.execute(select)
                return res.fetchone()
        return self._cache_db_row

    def get_content(self):
        """Return content to be displayed in UI"""
        # Convert markdown files to HTML
        if self.path.lower().endswith('.md'):
            # Perform sanitisation of markdown after
            # conversion to HTML
            content = super(ModuleVersionFile, self).get_content(sanitise=False)
            content = convert_markdown_to_html(file_name=self.file_name, markdown_html=content)
            # return content
            content = sanitise_html_content(content, allow_markdown_html=True)
        else:
            content = super(ModuleVersionFile, self).get_content()
            content = '<pre>' + content + '</pre>'
        return content
