# SPDX-License-Identifier: MIT
"""Private, versioned local references for the 0.5.0 protection runtime."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import atomic_json, private_directory
from .age_reference_cipher import LocalAgeReferenceCipher, decode_ciphertext, encode_ciphertext


_MAX_REFERENCE_BYTES = 128 * 1024
_MAX_PLAINTEXT_REFERENCE_BYTES = 64 * 1024
_SECRET = re.compile(r"secret://([a-z0-9.-]+)/([A-Za-z0-9._-]+)@v([1-9][0-9]*)")
_SOURCE = re.compile(r"source://postgresql/([A-Za-z0-9._-]+)@v([1-9][0-9]*)")
_AGE_KEY = re.compile(r"age/([A-Za-z0-9._-]+)@v([1-9][0-9]*)")
_AGE_RECIPIENT = re.compile(r"age1[0-9a-z]{50,60}")


@dataclass(frozen=True)
class S3Credential:
    access_key: str
    secret_key: str
    session_token: str = ""

    def __repr__(self):
        return "S3Credential(<redacted>)"


@dataclass(frozen=True)
class PostgreSQLSourceConfig:
    host: str
    port: int
    credential_ref: str


class ProtectedReferenceStore:
    """Manage immutable local references under owner-only filesystem permissions."""

    def __init__(self, directory, *, cipher=None, key_directory=None):
        self.directory = private_directory(directory)
        key_root = (Path(key_directory).expanduser().absolute() if key_directory else
                    self.directory.parent / "protection-keys")
        self.cipher = cipher or LocalAgeReferenceCipher(key_root)

    @staticmethod
    def _digest(reference):
        return hashlib.sha256(reference.encode("utf-8")).hexdigest()

    def _path(self, category, reference):
        root = private_directory(self.directory / category)
        return root / (self._digest(reference) + ".json")

    @staticmethod
    def _unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    def _read(self, category, reference, schema, *, migrate_legacy=True):
        path = self._path(category, reference)
        if path.is_symlink():
            raise OperationError("ops.protection.private_file")
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077
                    or info.st_size > _MAX_REFERENCE_BYTES):
                raise OperationError("ops.protection.private_file")
            with closing(os.fdopen(descriptor, "rb")) as stream:
                descriptor = -1
                payload = stream.read(_MAX_REFERENCE_BYTES + 1)
            if len(payload) > _MAX_REFERENCE_BYTES:
                raise OperationError("ops.protection.private_file")
            record = json.loads(payload.decode("utf-8"), object_pairs_hook=self._unique_pairs)
        except FileNotFoundError:
            raise OperationError("ops.protection.reference_missing") from None
        except OperationError:
            raise
        except (OSError, UnicodeError, ValueError, TypeError):
            raise OperationError("ops.protection.reference_invalid") from None
        finally:
            if "descriptor" in locals() and descriptor >= 0:
                os.close(descriptor)
        legacy_plaintext = category == "references" and isinstance(record, dict) \
            and "storageFormat" not in record
        if category == "references" and not legacy_plaintext:
            try:
                cleartext = self.cipher.decrypt(decode_ciphertext(record))
                if len(cleartext) > _MAX_PLAINTEXT_REFERENCE_BYTES:
                    raise OperationError("ops.protection.reference_invalid")
                record = json.loads(cleartext.decode("utf-8"),
                                    object_pairs_hook=self._unique_pairs)
            except OperationError:
                raise
            except (UnicodeError, ValueError, TypeError):
                raise OperationError("ops.protection.reference_invalid") from None
        if not isinstance(record, dict) or record.get("schemaVersion") != schema:
            raise OperationError("ops.protection.reference_invalid")
        if legacy_plaintext and migrate_legacy:
            lock = "reference-" + self._digest(category + "\0" + reference)
            with exclusive_lock(self.directory, lock):
                latest = self._read(category, reference, schema, migrate_legacy=False)
                if latest != record:
                    return latest
                cleartext = json.dumps(record, sort_keys=True, separators=(",", ":"),
                                       ensure_ascii=False).encode("utf-8")
                encrypted = encode_ciphertext(self.cipher.encrypt(cleartext))
                atomic_json(path, encrypted)
        return record

    def _save(self, category, identity, record, schema):
        if not isinstance(identity, str) or not identity:
            raise OperationError("ops.protection.reference_invalid")
        path = self._path(category, identity)
        lock = "reference-" + self._digest(category + "\0" + identity)
        with exclusive_lock(self.directory, lock):
            if path.exists() or path.is_symlink():
                existing = self._read(category, identity, schema, migrate_legacy=False)
                if existing != record:
                    raise OperationError("ops.protection.reference_conflict")
                return path
            if category == "references":
                cleartext = json.dumps(record, sort_keys=True, separators=(",", ":"),
                                       ensure_ascii=False).encode("utf-8")
                if len(cleartext) > _MAX_PLAINTEXT_REFERENCE_BYTES:
                    raise OperationError("ops.protection.reference_invalid")
                record = encode_ciphertext(self.cipher.encrypt(cleartext))
            atomic_json(path, record)
        return path

    @staticmethod
    def _text(value):
        return isinstance(value, str) and bool(value) and not any(ord(c) < 32 for c in value)

    @staticmethod
    def _reference(value, pattern, scope=None):
        match = pattern.fullmatch(value) if isinstance(value, str) else None
        if match is None or (scope is not None and match.group(1) != scope):
            raise OperationError("ops.protection.reference_invalid")
        return match

    def save_target(self, target_id, *, endpoint, bucket, region, credential_ref,
                    allow_private_http=False):
        from .identity import public_id
        from .s3_store import S3Config

        public_id(target_id)
        if (not self._reference(credential_ref, _SECRET, "s3")
                or type(allow_private_http) is not bool):
            raise OperationError("ops.protection.reference_invalid")
        try:
            S3Config.from_env({
                "ATLAS_S3_ENDPOINT": endpoint,
                "ATLAS_S3_BUCKET": bucket,
                "ATLAS_S3_REGION": region,
                "ATLAS_S3_TARGET_ID": target_id,
                "ATLAS_S3_ACCESS_KEY": "validation-key",
                "ATLAS_S3_SECRET_KEY": "validation-secret",
                "ATLAS_S3_INSECURE_LAB_HTTP": "1" if allow_private_http else "",
            })
        except OperationError:
            raise OperationError("ops.protection.reference_invalid") from None
        record = {
            "schemaVersion": "protection-s3-target/v1",
            "targetId": target_id,
            "endpoint": endpoint.rstrip("/"),
            "bucket": bucket,
            "region": region,
            "credentialRef": credential_ref,
            "allowPrivateHttp": allow_private_http,
        }
        return self._save("targets", target_id, record, record["schemaVersion"])

    def save_longhorn_target_binding(self, target_id, cluster_identity, target_name,
                                     backup_target_url_sha256):
        """Persist only the private target binding and a digest, never the Longhorn URL."""
        from .identity import public_id
        from .schema import identifier

        public_id(target_id)
        identifier(cluster_identity, uid=True)
        if (not isinstance(target_name, str)
                or not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", target_name)
                or not isinstance(backup_target_url_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", backup_target_url_sha256)):
            raise OperationError("ops.protection.reference_invalid")
        record = {"schemaVersion": "protection-longhorn-target/v1",
                  "targetId": target_id, "clusterIdentity": cluster_identity,
                  "backupTargetName": target_name,
                  "backupTargetUrlSha256": backup_target_url_sha256}
        identity = target_id + "\0" + cluster_identity
        return self._save("longhorn-targets", identity, record, record["schemaVersion"])

    def resolve_longhorn_target_binding(self, target_id, cluster_identity):
        """Resolve the immutable target name and URL digest for one cluster identity."""
        from .identity import public_id
        from .schema import identifier

        public_id(target_id)
        identifier(cluster_identity, uid=True)
        identity = target_id + "\0" + cluster_identity
        record = self._read("longhorn-targets", identity, "protection-longhorn-target/v1")
        required = {"schemaVersion", "targetId", "clusterIdentity", "backupTargetName",
                    "backupTargetUrlSha256"}
        if (record.keys() != required or record["targetId"] != target_id
                or record["clusterIdentity"] != cluster_identity
                or not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", record["backupTargetName"])
                or not re.fullmatch(r"[0-9a-f]{64}", record["backupTargetUrlSha256"])):
            raise OperationError("ops.protection.reference_invalid")
        return {"backupTargetName": record["backupTargetName"],
                "backupTargetUrlSha256": record["backupTargetUrlSha256"]}

    def save_longhorn_restore_cluster_binding(self, restore_target_id, cluster_identity):
        """Bind a restore target ID to exactly one Kubernetes cluster identity."""
        from .identity import public_id
        from .schema import identifier

        public_id(restore_target_id)
        identifier(cluster_identity, uid=True)
        record = {"schemaVersion": "longhorn-restore-cluster/v1",
                  "restoreTargetId": restore_target_id, "clusterIdentity": cluster_identity}
        return self._save("longhorn-restore-clusters", restore_target_id,
                          record, record["schemaVersion"])

    def resolve_longhorn_restore_cluster_binding(self, restore_target_id):
        """Resolve the cluster identity pinned to one logical restore target."""
        from .identity import public_id
        from .schema import identifier

        public_id(restore_target_id)
        record = self._read("longhorn-restore-clusters", restore_target_id,
                            "longhorn-restore-cluster/v1")
        if (record.keys() != {"schemaVersion", "restoreTargetId", "clusterIdentity"}
                or record["restoreTargetId"] != restore_target_id):
            raise OperationError("ops.protection.reference_invalid")
        identifier(record["clusterIdentity"], uid=True)
        return {"restoreTargetId": restore_target_id,
                "clusterIdentity": record["clusterIdentity"]}

    def save_s3_credential(self, reference, *, access_key, secret_key, session_token=""):
        self._reference(reference, _SECRET, "s3")
        if not all(self._text(value) for value in (access_key, secret_key)):
            raise OperationError("ops.protection.reference_invalid")
        if session_token and not self._text(session_token):
            raise OperationError("ops.protection.reference_invalid")
        record = {"schemaVersion": "protection-s3-credential/v1", "reference": reference,
                  "accessKey": access_key, "secretKey": secret_key,
                  "sessionToken": session_token}
        return self._save("references", reference, record, record["schemaVersion"])

    def save_postgresql_credential(self, reference, *, username, password):
        self._reference(reference, _SECRET, "postgresql")
        if (not self._text(username) or not self._text(password)
                or any(char in username for char in ":\r\n")):
            raise OperationError("ops.protection.reference_invalid")
        record = {"schemaVersion": "protection-postgresql-credential/v1",
                  "reference": reference, "username": username, "password": password}
        return self._save("references", reference, record, record["schemaVersion"])

    def save_postgresql_source(self, reference, *, host, port, credential_ref,
                               tls_ca_path=None):
        from .postgresql_backup import _HOST, _tls_ca_fingerprint

        self._reference(reference, _SOURCE)
        self._reference(credential_ref, _SECRET, "postgresql")
        if (not isinstance(host, str) or not _HOST.fullmatch(host)
                or type(port) is not int or not 1 <= port <= 65535):
            raise OperationError("ops.protection.reference_invalid")
        try:
            tls_ca_fingerprint = _tls_ca_fingerprint(tls_ca_path)
        except OperationError:
            raise OperationError("ops.protection.reference_invalid") from None
        record = {"schemaVersion": "protection-postgresql-source/v1",
                  "reference": reference, "host": host, "port": port,
                  "credentialRef": credential_ref, "tlsCAPath": tls_ca_path,
                  "tlsCAFingerprint": tls_ca_fingerprint}
        return self._save("references", reference, record, record["schemaVersion"])

    def save_age_recipient(self, reference, *, recipient):
        self._reference(reference, _AGE_KEY)
        if not isinstance(recipient, str) or not _AGE_RECIPIENT.fullmatch(recipient):
            raise OperationError("ops.protection.reference_invalid")
        record = {"schemaVersion": "protection-age-recipient/v1",
                  "reference": reference, "recipient": recipient}
        return self._save("references", reference, record, record["schemaVersion"])

    def resolve_s3_credential(self, reference):
        self._reference(reference, _SECRET, "s3")
        record = self._read("references", reference, "protection-s3-credential/v1")
        if (record.keys() != {"schemaVersion", "reference", "accessKey", "secretKey", "sessionToken"}
                or record["reference"] != reference
                or not self._text(record["accessKey"]) or not self._text(record["secretKey"])
                or (record["sessionToken"] and not self._text(record["sessionToken"]))):
            raise OperationError("ops.protection.reference_invalid")
        return S3Credential(record["accessKey"], record["secretKey"], record["sessionToken"])

    def resolve_postgresql_credential(self, reference):
        from .postgresql_backup import PostgreSQLLogin

        self._reference(reference, _SECRET, "postgresql")
        record = self._read("references", reference, "protection-postgresql-credential/v1")
        if (record.keys() != {"schemaVersion", "reference", "username", "password"}
                or record["reference"] != reference or not self._text(record["username"])
                or not self._text(record["password"])
                or any(char in record["username"] for char in ":\r\n")):
            raise OperationError("ops.protection.reference_invalid")
        return PostgreSQLLogin(record["username"], record["password"])

    def resolve_postgresql_source(self, reference, recovery_key_ref):
        from .postgresql_backup import PostgreSQLSource, _tls_ca_fingerprint

        self._reference(reference, _SOURCE)
        self._reference(recovery_key_ref, _AGE_KEY)
        record = self._read("references", reference, "protection-postgresql-source/v1")
        if (record.keys() != {"schemaVersion", "reference", "host", "port", "credentialRef",
                              "tlsCAPath", "tlsCAFingerprint"}
                or record["reference"] != reference or not self._text(record["host"])
                or type(record["port"]) is not int or not 1 <= record["port"] <= 65535):
            raise OperationError("ops.protection.reference_invalid")
        self._reference(record["credentialRef"], _SECRET, "postgresql")
        try:
            if _tls_ca_fingerprint(record["tlsCAPath"]) != record["tlsCAFingerprint"]:
                raise OperationError("ops.protection.reference_invalid")
        except OperationError:
            raise OperationError("ops.protection.reference_invalid") from None
        return PostgreSQLSource(record["host"], record["port"],
                                record["credentialRef"], recovery_key_ref,
                                record["tlsCAPath"])

    def resolve_source_config(self, reference, recovery_key_ref):
        """Resolve a versioned PostgreSQL source profile plus a policy-bound key ref."""
        return self.resolve_postgresql_source(reference, recovery_key_ref)

    def resolve_age_recipient(self, reference):
        self._reference(reference, _AGE_KEY)
        record = self._read("references", reference, "protection-age-recipient/v1")
        if (record.keys() != {"schemaVersion", "reference", "recipient"}
                or record["reference"] != reference
                or not isinstance(record["recipient"], str)
                or not _AGE_RECIPIENT.fullmatch(record["recipient"])):
            raise OperationError("ops.protection.reference_invalid")
        return record["recipient"]

    def resolve(self, reference):
        """Implement the secret and public-recipient resolver ports by reference type."""
        if isinstance(reference, str) and _AGE_KEY.fullmatch(reference):
            return self.resolve_age_recipient(reference)
        match = self._reference(reference, _SECRET)
        if match.group(1) == "s3":
            return self.resolve_s3_credential(reference)
        if match.group(1) == "postgresql":
            return self.resolve_postgresql_credential(reference)
        raise OperationError("ops.protection.reference_invalid")

    def create_s3_object_store(self, target_id, credential_ref):
        from .s3_store import S3Config, S3Store

        from .identity import public_id
        public_id(target_id)
        self._reference(credential_ref, _SECRET, "s3")
        target = self._read("targets", target_id, "protection-s3-target/v1")
        if (target.keys() != {"schemaVersion", "targetId", "endpoint", "bucket", "region",
                              "credentialRef", "allowPrivateHttp"}
                or target["targetId"] != target_id or target["credentialRef"] != credential_ref
                or type(target["allowPrivateHttp"]) is not bool):
            raise OperationError("ops.protection.s3_target")
        credential = self.resolve_s3_credential(credential_ref)
        env = {"ATLAS_S3_ENDPOINT": target["endpoint"], "ATLAS_S3_BUCKET": target["bucket"],
               "ATLAS_S3_REGION": target["region"], "ATLAS_S3_TARGET_ID": target_id,
               "ATLAS_S3_ACCESS_KEY": credential.access_key,
               "ATLAS_S3_SECRET_KEY": credential.secret_key,
               "ATLAS_S3_SESSION_TOKEN": credential.session_token}
        if target["allowPrivateHttp"]:
            env["ATLAS_S3_INSECURE_LAB_HTTP"] = "1"
        try:
            return S3Store(S3Config.from_env(env))
        except OperationError:
            raise OperationError("ops.protection.s3_target") from None

    def create(self, target_id, credential_ref):
        """Implement TargetObjectStoreFactory without exposing resolved credentials."""
        return self.create_s3_object_store(target_id, credential_ref)

    def create_for_target(self, target_id):
        """Resolve the immutable S3 target profile for read-only recovery operations."""
        from .identity import public_id

        public_id(target_id)
        target = self._read("targets", target_id, "protection-s3-target/v1")
        if (target.keys() != {"schemaVersion", "targetId", "endpoint", "bucket", "region",
                              "credentialRef", "allowPrivateHttp"}
                or target["targetId"] != target_id):
            raise OperationError("ops.protection.s3_target")
        return self.create_s3_object_store(target_id, target["credentialRef"])
