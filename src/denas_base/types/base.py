# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

import abc

import msgspec
from boto3.dynamodb.types import Binary, TypeDeserializer, TypeSerializer

from ..util import cleanup_decimals, isotime


class BaseObjectMeta(msgspec.StructMeta, abc.ABCMeta):
    def __new__(mcls, name, bases, namespace, **struct_config):
        struct_config.setdefault("kw_only", True)
        return super().__new__(mcls, name, bases, namespace, **struct_config)


def _unwrap_binary(value):
    """Replace boto3 Binary wrappers with bytes, recursively."""
    if isinstance(value, Binary):
        return value.value
    if isinstance(value, dict):
        return {k: _unwrap_binary(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unwrap_binary(v) for v in value]
    return value


# tag_field "type" sets the class name as the `type` field when serializing.
class BaseObject(msgspec.Struct, tag=True, tag_field="type",
                 metaclass=BaseObjectMeta):
    """A row in the DENAS table.

    Every row carries type, type_version, created_at, updated_at (UTC),
    version and creator.

    * updated_at changes on every write to the row, including writes DENAS
      makes as a side effect (balances, counters, a Rule's next_date), so a
      dump of changes since some time sees them.
    * version increases only when a caller updates the entity. Side-effect
      writes never bump it, so a caller's version-fenced update isn't failed
      by unrelated activity such as a Transaction touching an Account's
      balance.
    * creator is a label the caller supplies at creation, never changed and
      never authenticated; see util.validate_creator.

    KEY_ATTRS maps each key attribute to its format string. Key attributes
    whose index the row is not currently in are None, and serialize() omits
    them, which is how the indexes stay sparse; see index_membership().

    TRANSIENT_ATTRS are computed when the row is read and never stored.
    Rows with transient fields below the top level (a line's path) drop them
    in storage_builtins().
    """

    type_version: str
    creator: str

    # Resolved in __post_init__ when not supplied.
    created_at: str | None = None
    updated_at: str | None = None
    version: int = 1

    @property
    @abc.abstractmethod
    def KEY_ATTRS(self):
        pass

    TRANSIENT_ATTRS = frozenset()

    @classmethod
    def from_item(cls, item, *, td=None):
        if td is None:
            td = TypeDeserializer()

        deserialized = {k: td.deserialize(v) for k, v in item.items()}
        deserialized = _unwrap_binary(cleanup_decimals(deserialized))

        return msgspec.convert(deserialized, cls)

    def __post_init__(self):
        if not self.created_at:
            self.created_at = isotime()

        if not self.updated_at:
            self.updated_at = self.created_at

        # Rows read back from the table already carry their keys; only a new
        # object renders them.
        if getattr(self, "PK", None) is None:
            self.render_keys()

    def index_membership(self):
        """Which key attribute groups this row should currently carry.

        Returns:
            set[str]: prefixes such as {"GSI1", "GSI2"}. PK and SK are always
                carried. Subclasses with sparse index entries override this.
        """
        return {attr[:4] for attr in self.KEY_ATTRS if attr.startswith("GSI")}

    def render_keys(self):
        """(Re)render every key attribute from the current field values.

        Called on construction and again by any write that changes a field a
        key is composed from (a status, a date), so the keys never drift from
        the fields. Rendered from one snapshot, so no key may be composed from
        another key.
        """
        fields = self.dict()
        member_of = self.index_membership()
        for attr, format_str in self.KEY_ATTRS.items():
            if attr in ("PK", "SK") or attr[:4] in member_of:
                setattr(self, attr, format_str.format(**fields))
            else:
                setattr(self, attr, None)

    def dict(self):
        return msgspec.to_builtins(self)

    def public_dict(self):
        """dict() without the DynamoDB key attributes, which are storage
        details that should not leak to API consumers. bytes fields (a
        Transaction's gzipped history) come out base64-encoded."""
        return {k: v for k, v in self.dict().items() if k not in self.KEY_ATTRS}

    def serialize(self, *, ts=None):
        """Serialize this object to a DynamoDB item.

        A key attr that is None is omitted rather than written as NULL, which
        DynamoDB rejects for an index key; that is how a row stays out of a
        sparse index. Other None fields serialize as NULL so they round-trip.
        Transient attributes are never stored. bytes stay binary (B).
        """
        if ts is None:
            ts = TypeSerializer()

        return {k: ts.serialize(v)
                for k, v in self.storage_builtins().items()
                if v is not None or k not in self.KEY_ATTRS}

    def storage_builtins(self):
        """This row as builtins, as stored: transient attributes left out,
        bytes kept as bytes. Subclasses with transient fields nested below
        the top level extend this to drop those too."""
        builtins = msgspec.to_builtins(self, builtin_types=(bytes,))
        return {k: v for k, v in builtins.items()
                if k not in self.TRANSIENT_ATTRS}

    def serialized_pk(self, *, ts=None):
        if ts is None:
            ts = TypeSerializer()

        return {
            "PK": ts.serialize(self.PK),
            "SK": ts.serialize(self.SK),
        }
